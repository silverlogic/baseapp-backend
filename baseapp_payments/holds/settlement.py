"""Settling a scheduled hold's off-session placement: claiming it, creating it, and
recording its outcome."""

import datetime
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import stripe
from django.db import transaction
from django.db.models import Model
from django.utils import timezone

from .. import utils
from ..hold_targets import (
    HoldTarget,
    deferral_enabled,
)
from ..signals import (
    card_hold_authorized,
    card_hold_failed,
    card_hold_released,
    send_on_commit,
)
from ..utils import (
    CONFIGURATION_STRIPE_ERRORS,
    OFF_SESSION_HOLD_EXPIRY_FALLBACK,
    PAYMENT_INTENT_EXPAND,
    cancel_payment_intent_quietly,
    hold_expiry,
    is_idempotent_replay,
    stripe_field,
    stripe_id,
)

if TYPE_CHECKING:
    from ..models import AbstractCardHold
from .base import (
    PLACEMENT_CLAIM_TIMEOUT,
    PlacementResult,
    PlacementStatus,
    _holds,
    _placement_failure,
    _today,
    deferred_hold_on,
    hold_on_for,
    logger,
    price,
)
from .pending import (
    release_on_commit,
)
from .state import (
    _release_scheduled,
    _track_stray,
)
from .stripe_api import (
    _CANCELLABLE_STATUSES,
    retrieve_payment_intent,
    scheduled_idempotency_key,
)
from .targets import (
    _card_of_hold,
    _lock_target_and_hold,
    _registered,
    _seen,
    _why_not_holdable,
)


@dataclass
class _PlacementClaim:
    hold: "AbstractCardHold"
    # None: the hold's target was deleted while its placement was unsettled.
    adapter: HoldTarget | None
    claimed_at: datetime.datetime


_CLEARED_PLACEMENT = {
    "placement_key": "",
    "placement_amount_cents": None,
    "placement_sent_at": None,
}


def _claim_placement(card_hold_id: int) -> "_PlacementClaim | PlacementResult | None":
    """Under the target's lock, then the hold's, claim a scheduled hold for one
    off-session placement (committed before Stripe is called).

    A placement already claimed by a live call answers ``in_progress``. A first claim
    (nothing while ``CARD_HOLDS_DEFERRAL_ENABLED`` is off) re-checks the target (gone or
    cancelled, or done with the card: released here with no Stripe call; outside
    ``filter_holdable``: left scheduled), checks the day has come, prices the target
    now, and records the idempotency key and amount. A claim of a placement whose earlier
    create had no usable answer (``placement_key`` set) keeps that key and amount
    whatever the target's state or the setting, so Stripe replays or settles it; that
    includes a hold whose target was deleted since (unlinked), whose replayed
    authorization is then cancelled.
    """
    CardHold = _holds()
    seen = _seen(card_hold_id, status=CardHold.Status.SCHEDULED)
    if seen is None:
        return None
    adapter = None
    if seen.target_document_id is not None:
        registered = _registered(seen)
        if registered is None:
            return None
        adapter = registered[1]
    elif not seen.placement_key:
        return None
    now = timezone.now()
    with transaction.atomic():
        target, hold = _lock_target_and_hold(seen, adapter, status=CardHold.Status.SCHEDULED)
        if hold is None:
            return None
        if hold.placement_claimed_at and hold.placement_claimed_at > now - PLACEMENT_CLAIM_TIMEOUT:
            return PlacementResult(PlacementStatus.IN_PROGRESS, target=target, hold=hold)
        fields = ["placement_claimed_at", "modified"]
        if not hold.placement_key:
            if adapter is None or not deferral_enabled():
                return None
            reason = _why_not_holdable(adapter, target)
            if reason:
                _release_scheduled(hold.pk, reason)
                return PlacementResult(PlacementStatus.REFUSED, target=target, hold=hold)
            if reason is not None:
                return PlacementResult(PlacementStatus.REFUSED, target=target, hold=hold)
            # Read from the target now, not the stored day: its date may have moved while
            # an earlier key was being settled (a reschedule that answered ``in_progress``
            # and gave up), and a fresh key must not place weeks before the new window.
            hold_on = hold_on_for(adapter, target)
            if hold.hold_on != hold_on:
                hold.hold_on = hold_on
                hold.save(update_fields=["hold_on", "modified"])
            if hold_on > _today():
                return PlacementResult(PlacementStatus.SCHEDULED, target=target, hold=hold)
            estimated, buffer, amount = price(adapter, target, _card_of_hold(hold))
            if amount <= 0:
                _fail(hold, target, adapter, "nothing_to_hold")
                return PlacementResult(PlacementStatus.DECLINED, target=target, hold=hold)
            hold.estimated_amount_cents = estimated
            hold.buffer_percent = buffer
            hold.amount_cents = amount
            hold.placement_key = scheduled_idempotency_key(hold)
            hold.placement_amount_cents = amount
            hold.placement_sent_at = now
            fields += [
                "estimated_amount_cents",
                "buffer_percent",
                "amount_cents",
                "placement_key",
                "placement_amount_cents",
                "placement_sent_at",
            ]
        elif hold.placement_sent_at is None:
            # A key on record with no first send: counted from now, never left unbounded.
            hold.placement_sent_at = now
            fields.append("placement_sent_at")
        hold.placement_claimed_at = now
        hold.save(update_fields=fields)
    return _PlacementClaim(hold=hold, adapter=adapter, claimed_at=now)


def _create_off_session(hold: "AbstractCardHold") -> tuple[Any, Exception | None]:
    """The off-session, manual-capture PaymentIntent of a claimed scheduled hold, with
    its claimed key and amount: ``(payment_intent, None)`` or ``(None, error)``. A
    replay is re-read, so its live state is what's settled."""
    try:
        payment_intent = utils.get_stripe().PaymentIntent.create(
            amount=hold.placement_amount_cents,
            currency=hold.currency,
            customer=hold.stripe_customer_id,
            payment_method=hold.stripe_payment_method_id,
            allowed_payment_method_types=["card"],
            capture_method="manual",
            confirm=True,
            off_session=True,
            metadata={
                "user_id": str(hold.customer_id),
                "attempt_id": str(hold.attempt_id),
                "card_hold_id": str(hold.pk),
            },
            expand=PAYMENT_INTENT_EXPAND,
            idempotency_key=hold.placement_key,
        )
        if is_idempotent_replay(payment_intent):
            payment_intent = retrieve_payment_intent(stripe_id(payment_intent))
    except stripe.StripeError as error:
        return None, error
    return payment_intent, None


def _fail(
    hold: "AbstractCardHold",
    target: Model,
    adapter: HoldTarget,
    code: str,
    payment_intent_id: str | None = None,
) -> None:
    """Mark a locked scheduled hold ``failed`` (final, unless staff retry it:
    :func:`retry_failed_hold`), and once that commits send
    ``card_hold_failed`` and let the adapter tell staff. The customer isn't told."""
    CardHold = type(hold)
    hold.status = CardHold.Status.FAILED
    hold.failed_at = timezone.now()
    hold.failure_code = code[:64]
    hold.placement_claimed_at = None
    if payment_intent_id and hold.stripe_payment_intent_id is None:
        hold.stripe_payment_intent_id = payment_intent_id
    hold.save()
    logger.warning("Card hold %s failed off-session: %s", hold.pk, code)
    send_on_commit(card_hold_failed, hold=hold, target=target)
    transaction.on_commit(lambda: adapter.notify_hold_failed(target, hold), robust=True)


def _settle_placement(
    claim: _PlacementClaim, payment_intent: Any, error: Exception | None
) -> PlacementResult:
    """Record what the off-session create ended in, under the target's lock, then the
    hold's: ``authorized`` (``placed``); ``failed`` (``declined``, final, staff told);
    or, with no usable answer, still ``scheduled`` with its key, for the next sweep to
    retry (``in_progress``). A target that may no longer take the hold has its new
    authorization released (and a refusal recorded without telling staff)."""
    CardHold = _holds()
    payment_intent_id = stripe_id(payment_intent) if payment_intent is not None else None
    if payment_intent_id is None and error is not None:
        payment_intent_id = stripe_id(stripe_field(getattr(error, "error", None), "payment_intent"))
    failure = _placement_failure(payment_intent, error)
    succeeded = failure is None and error is None and payment_intent is not None
    succeeded = succeeded and stripe_field(payment_intent, "status") == "requires_capture"
    seen = claim.hold
    with transaction.atomic():
        target, hold = _lock_target_and_hold(
            seen,
            claim.adapter,
            status=CardHold.Status.SCHEDULED,
            placement_key=seen.placement_key,
        )
        if hold is None:
            # The hold moved on: another call took the claim over (this one outlived its
            # timeout) and replays the same key, or a webhook or lookup settled it.
            _drop_overtaken(seen.pk, payment_intent, error)
            return PlacementResult(PlacementStatus.IN_PROGRESS)
        if not succeeded and failure is None:
            if hold.placement_claimed_at == claim.claimed_at:
                hold.placement_claimed_at = None
                hold.save(update_fields=["placement_claimed_at", "modified"])
            # A bad or revoked key stops every placement until someone fixes it.
            log = logger.error if isinstance(error, CONFIGURATION_STRIPE_ERRORS) else logger.warning
            log(
                "No usable answer placing card hold %s off-session; the sweep retries",
                hold.pk,
                exc_info=error,
            )
            return PlacementResult(PlacementStatus.IN_PROGRESS, target=target, hold=hold)
        return _settle_locked(
            hold, target, claim.adapter, payment_intent, payment_intent_id, failure
        )


def _drop_overtaken(card_hold_id: int, payment_intent: Any, error: Exception | None) -> None:
    """Inside :func:`_settle_placement`'s transaction, the target already locked: a
    placement whose hold moved on before its answer was recorded. Its own PaymentIntent,
    when it isn't one the hold carries or carried (a webhook or lookup settled the hold
    with another) and may still authorize, is tracked as a stray, so it is cancelled after the
    commit and re-driven by the sweep instead of being dropped."""
    if payment_intent is None and error is not None:
        payment_intent = stripe_field(getattr(error, "error", None), "payment_intent")
    payment_intent_id = stripe_id(payment_intent) if payment_intent is not None else None
    if not payment_intent_id or stripe_field(payment_intent, "status") not in (
        _CANCELLABLE_STATUSES
    ):
        return
    hold = _holds().objects.select_for_update().filter(pk=card_hold_id).first()
    if (
        hold is None
        or payment_intent_id == hold.stripe_payment_intent_id
        or payment_intent_id in (hold.stray_payment_intent_ids or [])
        or payment_intent_id in (hold.previous_payment_intent_ids or [])
    ):
        return
    _track_stray(hold, payment_intent_id)


def _settle_locked(
    hold: "AbstractCardHold",
    target: Model | None,
    adapter: HoldTarget | None,
    payment_intent: Any,
    payment_intent_id: str | None,
    failure: str | None,
) -> PlacementResult:
    """Record the definite outcome of a scheduled hold's placement, under the target's
    lock and then the hold's: an authorization (``failure`` ``None``) or a refusal. Shared
    by the placement's own answer and by reconciliation (a webhook, a lookup)."""
    CardHold = type(hold)
    succeeded = failure is None
    reason = _why_not_holdable(adapter, target)
    if succeeded and reason is None and _too_early_for(adapter, target, payment_intent):
        # The target's date moved out of the window while this placement was in flight
        # (its reschedule answered ``in_progress`` and may have given up). Cancelled, confirmed, and the row
        # goes back to ``scheduled`` for the new date, as a rescheduled hold does.
        _release_new_authorization(hold, payment_intent, CardHold.ReleaseReason.RESCHEDULED)
        return PlacementResult(PlacementStatus.REFUSED, target=target, hold=hold)
    if succeeded and reason is None:
        hold.stripe_payment_intent_id = payment_intent_id
        hold.status = CardHold.Status.AUTHORIZED
        hold.amount_cents = stripe_field(payment_intent, "amount") or hold.amount_cents
        hold.expires_at = hold_expiry(payment_intent, OFF_SESSION_HOLD_EXPIRY_FALLBACK)
        # A retried failed hold that is now placed is an authorized hold like any other.
        hold.failed_at = None
        hold.failure_code = ""
        hold.placement_claimed_at = None
        for field, value in _CLEARED_PLACEMENT.items():
            setattr(hold, field, value)
        hold.save()
        send_on_commit(card_hold_authorized, hold=hold, target=target)
        return PlacementResult(PlacementStatus.PLACED, target=target, hold=hold)
    if succeeded:
        _release_new_authorization(hold, payment_intent, reason)
        return PlacementResult(PlacementStatus.REFUSED, target=target, hold=hold)
    if reason:
        # Refused, but the target can't take a hold any more anyway: nobody to tell.
        hold.placement_claimed_at = None
        for field, value in _CLEARED_PLACEMENT.items():
            setattr(hold, field, value)
        hold.save()
        _release_scheduled(hold.pk, reason)
        if payment_intent_id:
            transaction.on_commit(
                lambda: cancel_payment_intent_quietly(payment_intent_id), robust=True
            )
        return PlacementResult(PlacementStatus.REFUSED, target=target, hold=hold)
    _fail(hold, target, adapter, failure, payment_intent_id)
    if payment_intent_id and stripe_field(payment_intent, "status") == "requires_action":
        # Nothing is held on it; cancelled so it doesn't linger in Stripe.
        transaction.on_commit(lambda: cancel_payment_intent_quietly(payment_intent_id), robust=True)
    return PlacementResult(PlacementStatus.DECLINED, target=target, hold=hold)


def _too_early_for(adapter: HoldTarget | None, target: Model | None, payment_intent: Any) -> bool:
    """Whether an authorization that just settled is for a date that has since moved out
    of the window. Not whether it lapses before the date: a card whose authorizations are
    shorter than the window would then be placed and released again on every sweep."""
    if adapter is None or target is None:
        return False
    return deferred_hold_on(adapter, target) is not None


def _release_new_authorization(hold: "AbstractCardHold", payment_intent: Any, reason: str) -> None:
    """A placement authorized for a target that may no longer take it (a retried
    create settled after the target was cancelled, say). The hold is released with the
    new PaymentIntent and its expiry on it, unconfirmed, and the release task cancels
    it; until Stripe confirms the cancel, the sweep re-drives it and :func:`capture`
    never charges (the authorization may still be live).

    A target that must not get its hold any more is released for ``reason``. One only
    outside ``filter_holdable`` is released ``not_holdable``: once the cancel is
    confirmed it goes back to ``scheduled`` (:func:`_back_to_scheduled`, by
    :func:`reschedule_hold` or the sweep), as a rescheduled hold does."""
    CardHold = type(hold)
    payment_intent_id = stripe_id(payment_intent)
    hold.placement_claimed_at = None
    for field, value in _CLEARED_PLACEMENT.items():
        setattr(hold, field, value)
    hold.stripe_payment_intent_id = payment_intent_id
    hold.expires_at = hold_expiry(payment_intent, OFF_SESSION_HOLD_EXPIRY_FALLBACK)
    hold.status = CardHold.Status.RELEASED
    hold.release_reason = reason or CardHold.ReleaseReason.NOT_HOLDABLE
    hold.release_confirmed_at = None
    hold.save()
    send_on_commit(card_hold_released, hold_id=hold.pk)
    release_on_commit(hold.pk, claimed=True, payment_intent_id=payment_intent_id)

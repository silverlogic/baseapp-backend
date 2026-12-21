"""Releasing a hold: cancelling its authorization in Stripe, and releasing it so the
amount can be charged afresh."""

from typing import TYPE_CHECKING, Any

from django.db import transaction
from django.utils import timezone

from .. import utils
from ..hold_targets import (
    is_cancelled,
    is_card_released,
    target_for_content_type_id,
)
from ..signals import (
    card_hold_released,
    send_on_commit,
)
from ..utils import (
    stripe_field,
)

if TYPE_CHECKING:
    from ..models import AbstractCardHold
from .base import (
    CAPTURE_CLAIM_TIMEOUT,
    GONE,
    LAPSED_CANCELLATION_REASONS,
    OUR_CANCELLATION_REASON,
    _Cancel,
    _ensure_outside_transaction,
    _ForCharge,
    _holds,
    logger,
)
from .state import (
    _claim_capture,
    _expired,
    _forget_stray,
    _record_capture_from_stripe,
    _release_capture_claim,
    _release_scheduled,
    mark_released,
)
from .stripe_api import (
    _cancel_payment_intent,
    retrieve_payment_intent,
)


def _claim_for_release(
    card_hold_id: int, *, card_released: bool = False
) -> tuple["AbstractCardHold | None", bool, str]:
    """Decide, under the target's lock and then the hold's, whether to release the hold.

    Returns ``(hold, claimed, reason)``; ``hold`` is ``None`` when nothing may be
    cancelled: the hold is closed, or its target is alive and not cancelled (nor done
    with the card, when ``card_released``, with no charge in flight). A target that no
    longer exists counts as cancelled. An unlinked pending hold is claimed (marked
    released) here, so placing, which only links pending holds, can no longer link it
    while we cancel. ``reason`` is the ``ReleaseReason`` to record.

    A ``scheduled`` hold (or a ``saved`` card) holds nothing in Stripe: it is released
    here, under the locks, and confirmed, so the caller's cancel has no PaymentIntent to
    call Stripe for. One whose placement is under way is left to the placement, which
    settles it, and one a live :func:`capture` claims is left to that capture (the sweep
    retries it later).
    """
    CardHold = _holds()
    Reason = CardHold.ReleaseReason
    seen = (
        CardHold.objects.filter(pk=card_hold_id)
        .releasable()
        .select_related("target_document")
        .first()
    )
    if seen is None:
        return None, False, ""
    registered = None
    if seen.target_document_id is not None:
        registered = target_for_content_type_id(seen.target_document.content_type_id)
        if registered is None:
            logger.error("Card hold %s backs an unregistered target; not releasing it", seen.pk)
            return None, False, ""

    with transaction.atomic():
        alive = None
        if registered is not None:
            alive = registered[1].lock(seen.target_document.object_id)
        hold = CardHold.objects.select_for_update().filter(pk=card_hold_id).releasable().first()
        if hold is None:
            return None, False, ""
        if hold.capture_claimed_at and hold.capture_claimed_at > (
            timezone.now() - CAPTURE_CLAIM_TIMEOUT
        ):
            # capture() settles it, or the sweep retries once the claim is gone.
            logger.info("Card hold %s is being captured; not releasing it now", hold.pk)
            return None, False, ""
        if hold.status == CardHold.Status.SCHEDULED and hold.placement_key:
            logger.info("Card hold %s is being placed; the placement settles it", hold.pk)
            return None, False, ""
        if hold.target_document_id != seen.target_document_id:
            # Linked since it was read, so its target's lock wasn't taken: next time.
            logger.info("Card hold %s changed target meanwhile; not releasing it now", hold.pk)
            return None, False, ""
        reason = Reason.CANCELLED if hold.target_document_id is not None else Reason.ABANDONED
        if registered is not None and alive is not None:
            adapter = registered[1]
            if is_cancelled(adapter, alive.pk):
                reason = Reason.CANCELLED
            elif (
                card_released
                and is_card_released(adapter, alive.pk)
                and not adapter.charge_may_be_in_flight(alive)
            ):
                reason = Reason.CARD_RELEASED
            else:
                logger.info("Card hold %s backs an active target; not releasing it", hold.pk)
                return None, False, ""
        if hold.target_document_id is None and hold.status == CardHold.Status.PENDING:
            hold.status = CardHold.Status.RELEASED
            hold.release_reason = reason
            hold.save(update_fields=["status", "release_reason", "modified"])
            send_on_commit(card_hold_released, hold_id=hold.pk)
            return hold, True, reason
        if hold.status in CardHold.UNPLACED_STATUSES:
            _release_scheduled(hold.pk, reason)
            hold.refresh_from_db()
            return hold, True, reason
        return hold, False, reason


def release(
    card_hold_id: int,
    *,
    claimed: bool = False,
    card_released: bool = False,
    payment_intent_id: str | None = None,
) -> bool:
    """Release a hold: cancel its PaymentIntent, then mark it released and confirmed.

    A ``scheduled`` hold is released with no Stripe call (nothing is held yet). Only an
    open or scheduled hold is touched, and only when its target is cancelled (or gone, or
    done with the card when ``card_released``). ``claimed``: the caller already marked
    the hold released under its lock, so only the cancel (and its confirmation) is left.
    Stripe is always asked, even past the hold's expiry (:func:`_cancel_payment_intent`):
    an already-canceled or missing PaymentIntent counts as released; one Stripe reports
    ``succeeded`` is marked captured, with the amount received, never released. Stripe is
    called with no lock held; transient errors propagate for the caller to retry. Returns
    whether the hold is now released.

    ``payment_intent_id`` (claimed releases): the authorization the claim was for. If the
    row was re-armed since, only that old PaymentIntent is cancelled; the row is left
    alone.
    """
    if not utils.stripe_configured():
        return False
    reason = ""
    if claimed:
        hold = _holds().objects.filter(pk=card_hold_id).first()
        if hold is None:
            return False
        payment_intent_id = payment_intent_id or hold.stripe_payment_intent_id
        if hold.stripe_payment_intent_id != payment_intent_id:
            outcome, _error = _cancel_payment_intent(payment_intent_id, hold.pk)
            if outcome == _Cancel.SUCCEEDED:
                logger.error(
                    "Card hold %s: PaymentIntent %s, which it doesn't carry, was captured",
                    hold.pk,
                    payment_intent_id,
                )
            if outcome != _Cancel.REFUSED and payment_intent_id in (
                hold.stray_payment_intent_ids or []
            ):
                _forget_stray(hold.pk, payment_intent_id)
            return outcome in GONE
    else:
        hold, claimed, reason = _claim_for_release(card_hold_id, card_released=card_released)
        if hold is None:
            return False
        payment_intent_id = hold.stripe_payment_intent_id
    outcome, _error = _cancel_payment_intent(payment_intent_id, hold.pk)
    if outcome == _Cancel.SUCCEEDED:
        _record_capture_from_stripe(hold.pk, payment_intent_id)
        return False
    if outcome == _Cancel.REFUSED:
        return False
    mark_released(hold.pk, payment_intent_id, confirmed=True, reason=reason)
    return True


def _cancelled_by_stripe_or_us(
    error: Exception | None, payment_intent_id: str, *, sent_before: bool
) -> bool:
    """Whether a PaymentIntent found ``canceled`` was cancelled by Stripe itself when its
    authorization lapsed (``cancellation_reason`` ``expired``, ``automatic`` before basil),
    or by an earlier cancel of ours whose answer was lost (``sent_before``, with our
    reason), rather than by someone who may have charged the card instead. Read from
    Stripe's error, else from Stripe."""
    intent = stripe_field(getattr(error, "error", None), "payment_intent")
    reason = stripe_field(intent, "cancellation_reason")
    if reason is None:
        reason = stripe_field(retrieve_payment_intent(payment_intent_id), "cancellation_reason")
    if reason in LAPSED_CANCELLATION_REASONS:
        return True
    return sent_before and reason == OUR_CANCELLATION_REASON


def _cancel_was_sent(card_hold_id: int, payment_intent_id: str) -> bool:
    """Whether a release for a charge already asked Stripe to cancel ``payment_intent_id``."""
    return (
        _holds()
        .objects.filter(pk=card_hold_id, cancel_sent_payment_intent_id=payment_intent_id)
        .exists()
    )


def _record_cancel_sent(card_hold_id: int, payment_intent_id: str) -> bool:
    """Record, before calling Stripe, that we are cancelling ``payment_intent_id`` for a
    charge. Returns whether an earlier call had already recorded it."""
    if _cancel_was_sent(card_hold_id, payment_intent_id):
        return True
    _holds().objects.filter(pk=card_hold_id).update(
        cancel_sent_payment_intent_id=payment_intent_id, modified=timezone.now()
    )
    return False


def _block_charge(card_hold_id: int, block: str) -> bool:
    """Record that a capture refused to charge the hold, so no later :func:`capture`
    charges it on its own (``charge_blocked_reason``); whether this call recorded it."""
    return bool(
        _holds()
        .objects.filter(pk=card_hold_id, charged_at__isnull=True, charge_blocked_reason="")
        .update(charge_blocked_reason=block, modified=timezone.now())
    )


def _cancelled_elsewhere(card_hold_id: int, payment_intent_id: str | None) -> None:
    """The authorization was cancelled outside the card hold services, by someone who
    may have charged the card instead: released ``lapsed`` (confirmed) and blocked."""
    CardHold = _holds()
    mark_released(
        card_hold_id, payment_intent_id, confirmed=True, reason=CardHold.ReleaseReason.LAPSED
    )
    _block_charge(card_hold_id, CardHold.ChargeBlock.LAPSED)
    logger.warning(
        "Card hold %s: PaymentIntent %s was cancelled outside capture(); never charged on top",
        card_hold_id,
        payment_intent_id,
    )


def _release_for_charge(
    hold: "AbstractCardHold", reason: str, *, charge_key: str = ""
) -> tuple[_ForCharge, Any]:
    """Release an open hold no money will be taken from. Returns the outcome and, for
    ``captured`` the PaymentIntent, for ``refused`` Stripe's error.

    Stripe is asked even for a hold past its expiry: it may have been captured (a
    capture that answered late), and then it is recorded captured, never released, and
    nothing is charged on top; a live authorization is cancelled before anything is
    charged. ``charge_key`` claims the charge in the same UPDATE that releases the hold.

    ``released`` only when this call's UPDATE released the row, and the PaymentIntent
    was cancelled now, was missing, was cancelled by Stripe when it lapsed, or by an
    earlier call of ours whose answer was lost (``cancel_sent_payment_intent_id``). One
    found cancelled by anyone else, or a row another call released meanwhile, is
    ``elsewhere``: never charge on top of it.
    """
    payment_intent_id = hold.stripe_payment_intent_id
    sent_before = bool(payment_intent_id) and _record_cancel_sent(hold.pk, payment_intent_id)
    outcome, error = _cancel_payment_intent(payment_intent_id, hold.pk)
    if outcome == _Cancel.SUCCEEDED:
        return _ForCharge.CAPTURED, _record_capture_from_stripe(hold.pk, payment_intent_id)
    if outcome == _Cancel.REFUSED:
        # Stripe answered and cancelled nothing: no cancel of ours is pending.
        _holds().objects.filter(pk=hold.pk, cancel_sent_payment_intent_id=payment_intent_id).update(
            cancel_sent_payment_intent_id="", modified=timezone.now()
        )
        return _ForCharge.REFUSED, error
    if outcome == _Cancel.WAS_CANCELED and not _cancelled_by_stripe_or_us(
        error, payment_intent_id, sent_before=sent_before
    ):
        _cancelled_elsewhere(hold.pk, payment_intent_id)
        return _ForCharge.ELSEWHERE, error
    if not mark_released(
        hold.pk, payment_intent_id, confirmed=True, reason=reason, charge_key=charge_key
    ):
        logger.warning("Card hold %s was released by another call meanwhile", hold.pk)
        return _ForCharge.ELSEWHERE, None
    return _ForCharge.RELEASED, None


def _released_for_charge(hold: "AbstractCardHold") -> bool:
    """Released ``for_charge`` and confirmed, by :func:`release_for_charge` (no charge
    claim, and no refused one: :func:`capture` never tried to charge it)."""
    CardHold = type(hold)
    return (
        hold.status == CardHold.Status.RELEASED
        and hold.release_reason == CardHold.ReleaseReason.FOR_CHARGE
        and hold.release_confirmed_at is not None
        and not hold.charge_key
        and not hold.charge_generation
    )


def release_for_charge(card_hold_id: int) -> bool:
    """Release a hold no money will be taken from, whatever its target's state.

    For right before the final amount is charged afresh on the card by the caller (it is
    above the amount held, or the hold expired), so the customer is never charged twice;
    and for a target settled without the hold. Never captures; a PaymentIntent Stripe
    reports captured is recorded as such. Stripe's transient errors propagate; any other
    refusal is logged and the hold left to lapse.

    Returns whether the hold is released for the caller's charge: charge afresh only
    then. ``True`` for a hold this call, or an earlier one, released ``for_charge``;
    ``False`` for anything else, including a PaymentIntent found cancelled by someone
    else, a hold :func:`capture` charged or refused to charge, and a hold being captured
    right now: it takes the same claim as :func:`capture`, so the two never run at once.

    The hold is recorded released ``for_charge``: it is never re-armed, and a later
    :func:`capture` of it charges nothing (the caller charges). A ``scheduled`` (or
    ``saved``) hold is released with no Stripe call, unless its placement is under way
    (``False``: retry); so is one released to go back to ``scheduled`` (``rescheduled``,
    ``not_holdable``) once Stripe confirmed its cancel (``False`` until then). Raises :class:`CardHoldInTransaction` inside a transaction: the
    claim must commit before Stripe is called.
    """
    _ensure_outside_transaction()
    CardHold = _holds()
    claimed_at = _claim_capture(card_hold_id)
    if claimed_at is None:
        logger.info("Card hold %s is being captured (or doesn't exist); not released", card_hold_id)
        return False
    try:
        hold = CardHold.objects.get(pk=card_hold_id)
        if hold.status in CardHold.UNPLACED_STATUSES:
            return _release_scheduled(hold.pk, CardHold.ReleaseReason.FOR_CHARGE)
        if hold.status in CardHold.OPEN_STATUSES:
            outcome, _detail = _release_for_charge(hold, CardHold.ReleaseReason.FOR_CHARGE)
            return outcome == _ForCharge.RELEASED
        if hold.release_reason in CardHold.BACK_TO_SCHEDULED_REASONS:
            # On its way back to scheduled: nothing of ours is held once Stripe confirmed
            # the cancel (until then, retry), and nobody charged.
            return bool(
                CardHold.objects.filter(
                    pk=hold.pk,
                    status=CardHold.Status.RELEASED,
                    release_reason=hold.release_reason,
                    release_confirmed_at__isnull=False,
                    charge_key="",
                    charge_generation=0,
                ).update(release_reason=CardHold.ReleaseReason.FOR_CHARGE, modified=timezone.now())
            )
        return _released_for_charge(hold)
    finally:
        _release_capture_claim(card_hold_id, claimed_at)


def _capturable(hold: "AbstractCardHold", amount_cents: int) -> bool:
    return (
        hold.status == type(hold).Status.AUTHORIZED
        and hold.expires_at is not None
        and not _expired(hold)
        and 0 < amount_cents <= hold.amount_cents
    )


def capturable_hold(card_hold_id: int, amount_cents: int) -> "AbstractCardHold | None":
    """The hold, when ``amount_cents`` can be captured from it: it is ``authorized``, not
    past its expiry, and ``0 < amount_cents <= amount held``. Reads the database only."""
    hold = _holds().objects.filter(pk=card_hold_id).first()
    return hold if hold is not None and _capturable(hold, amount_cents) else None

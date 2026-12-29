"""Capturing a hold (:func:`capture`)."""

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import stripe
from django.utils import timezone

from .. import utils
from ..utils import (
    payment_intent_status_of,
    stripe_field,
)

if TYPE_CHECKING:
    from ..models import AbstractCardHold
from .base import (
    LAPSED_AUTHORIZATION_CODES,
    CaptureResult,
    CaptureStatus,
    _captured,
    _ensure_outside_transaction,
    _holds,
    logger,
)
from .difference import (
    _settle_difference,
)
from .payments import (
    _charge_again,
    _charge_instead,
    _charge_key,
    _charge_once,
    _charge_released,
    _nothing_due,
)
from .releasing import (
    _block_charge,
    _cancel_was_sent,
    _cancelled_by_stripe_or_us,
    _cancelled_elsewhere,
    _capturable,
    _release_for_charge,
)
from .state import (
    _claim_capture,
    _expired,
    _release_capture_claim,
    _store_fee,
    mark_captured,
    mark_released,
)
from .stripe_api import (
    FEE_EXPAND,
    capture_idempotency_key,
    retrieve_payment_intent,
)


def capture(
    card_hold_id: int,
    amount_cents: int,
    *,
    charge: Callable[..., Any],
    idempotency_key: str | None = None,
) -> CaptureResult:
    """Take ``amount_cents`` once: capture the hold when it covers it; above a live hold,
    capture all of it and charge the difference; else charge the full amount.

    The entry point at the target's date for every target, with a hold or without one
    (a ``saved`` card: ``charge`` runs, once). One charge, never two:

    - the call first claims the hold (a conditional UPDATE, before any Stripe call); a
      concurrent call, or :func:`release_for_charge`, answers ``in_progress`` (``False``)
      and touches nothing;
    - a hold already ``captured`` answers ``captured`` again when it was for
      ``amount_cents`` (``not_captured`` otherwise), and ``charge`` never runs;
    - above an authorized, unexpired hold, the hold is captured in full first (so a
      refused difference never costs the held amount), then the difference is charged
      off-session to the hold's card by this module (:func:`_charge_difference`, key
      ``{prefix}-difference-{hold}-{n}``, claimed before it is sent): ``paid``, or
      ``partially_paid`` when the card refuses it. ``charge`` never runs on this path. A
      repeated call for the same amount answers from the database, resumes a difference
      that got no usable answer with the same key, or charges a refused one again with
      the next key;
    - ``charge`` runs only from these states: an open hold this call releases (Stripe
      confirms the cancel, or the authorization lapsed by itself); a ``scheduled`` hold
      never placed, a ``saved`` card, or a hold released to be rescheduled; a failed hold
      staff kept; or a charge this call's predecessor claimed and didn't finish. Every
      other state answers ``not_captured`` and charges nothing, now and on any retry: a
      hold released outside this call, an authorization someone else cancelled in
      Stripe, a capture the card declined (``charge_blocked_reason``);
    - ``charge`` is called as ``charge(idempotency_key=...)``, with
      :func:`charge_idempotency_key` (``{prefix}-charge-{hold}-{n}``): pass it to Stripe. The key is recorded (with when)
      before ``charge`` runs and ``charged_at`` once it returns; a repeated call answers
      ``charged`` from the database. A charge that raised (or a process that died
      mid-charge) is run again by the next call with the same key, so Stripe replays it
      instead of charging twice; but Stripe keeps a key only 24 hours, so a claim older
      than :data:`CHARGE_KEY_TTL` is never re-run: ``not_captured``, logged as an error,
      for you to reconcile with Stripe by hand;
    - a release Stripe refuses answers ``not_captured`` with the error, and nothing is
      charged;
    - no hold row with this id: ``not_captured``, nothing charged.

    - ``charge`` raising a definite refusal (``CardError``, a non-409
      ``InvalidRequestError``) answers ``declined``: the claim is dropped and the key's
      generation bumped, so the next call charges with a new key. Any other error (no
      usable answer: a connection error, a 5xx, a 429, a 409, a bad key) propagates and
      keeps the claim and its key;
    - ``amount_cents`` 0 releases the hold and charges nothing (``nothing_due``); with a
      charge claimed earlier that never finished, ``charge`` isn't re-run: ``in_progress``,
      logged as an error, the claim left as it is. A negative amount raises ``ValueError``.

    ``idempotency_key`` defaults to ``{prefix}-capture-{PaymentIntent}``, one per
    authorization; reuse it to resume an interrupted capture. Stripe's transient errors
    propagate. Raises :class:`CardHoldInTransaction` inside a transaction: the claims
    must commit before Stripe is called.
    """
    if amount_cents < 0:
        raise ValueError(f"capture() of card hold {card_hold_id}: amount_cents is negative")
    _ensure_outside_transaction()
    CardHold = _holds()
    claimed_at = _claim_capture(card_hold_id)
    if claimed_at is None:
        if CardHold.objects.filter(pk=card_hold_id).exists():
            return CaptureResult(CaptureStatus.IN_PROGRESS)
        # No row: nothing to claim on, and no record of what this id was. Charging blind
        # could charge a target twice.
        logger.error("capture() of card hold %s: no such hold; nothing charged", card_hold_id)
        return CaptureResult(CaptureStatus.NOT_CAPTURED)
    try:
        hold = CardHold.objects.get(pk=card_hold_id)
        return _capture_claimed(hold, amount_cents, charge=charge, idempotency_key=idempotency_key)
    finally:
        _release_capture_claim(card_hold_id, claimed_at)


def _capture_claimed(
    hold: "AbstractCardHold",
    amount_cents: int,
    *,
    charge: Callable[..., Any],
    idempotency_key: str | None,
) -> CaptureResult:
    """:func:`capture`, under the capture claim, with ``hold`` read after claiming it."""
    CardHold = type(hold)
    if hold.status == CardHold.Status.CAPTURED:
        if hold.difference_amount_cents:
            # Captured in full for an amount above the hold: the difference is settled
            # (or still due) on its own claim.
            return _settle_difference(hold, amount_cents)
        # The amount recorded answers it; Stripe is read only when none was.
        intent = None
        if hold.captured_amount_cents is None and hold.stripe_payment_intent_id:
            intent = retrieve_payment_intent(hold.stripe_payment_intent_id)
        return _captured(intent, amount_cents, recorded_cents=hold.captured_amount_cents)
    if hold.charge_key:
        if amount_cents == 0 and hold.charged_at is None and not hold.charge_blocked_reason:
            # Nothing is due now, but a charge was claimed and never answered: running it
            # again would take money, and dropping it would hide one that may have run.
            logger.error(
                "capture() of card hold %s for 0: its charge (key %s) never finished and may"
                " have run; not re-run. Check Stripe and settle it by hand.",
                hold.pk,
                hold.charge_key,
            )
            return CaptureResult(CaptureStatus.IN_PROGRESS)
        # Charged instead before (answered from the database), or a charge to resume.
        return _charge_once(hold.pk, charge, amount_cents)
    if hold.charge_blocked_reason:
        logger.warning(
            "Card hold %s: an earlier capture refused to charge it (%s); not charging",
            hold.pk,
            hold.charge_blocked_reason,
        )
        return CaptureResult(CaptureStatus.NOT_CAPTURED)
    if amount_cents == 0:
        return _nothing_due(hold)
    if hold.charge_generation:
        return _charge_again(hold, charge, amount_cents)
    if hold.status == CardHold.Status.RELEASED:
        return _charge_released(hold, charge, amount_cents)
    if hold.status == CardHold.Status.FAILED and hold.kept_at is None:
        logger.warning("Card hold %s failed and staff haven't kept it; not charging", hold.pk)
        return CaptureResult(CaptureStatus.NOT_CAPTURED)
    if _above_live_hold(hold, amount_cents):
        return _capture_above_hold(
            hold, amount_cents, charge=charge, idempotency_key=idempotency_key
        )
    if not _capturable(hold, amount_cents):
        return _charge_instead(hold, amount_cents, charge)
    if not _ask_capture(hold, amount_cents):
        return CaptureResult(CaptureStatus.IN_PROGRESS)
    return _capture_from_hold(hold, amount_cents, charge=charge, idempotency_key=idempotency_key)


def _ask_capture(
    hold: "AbstractCardHold", amount_cents: int, *, difference: int | None = None
) -> bool:
    """Before a capture of ``hold`` is sent (a conditional UPDATE, committed first): record
    the final amount asked (``requested_amount_cents``), that a capture was sent
    (``capture_sent_at``, the first time), and the ``difference`` planned above the hold.

    Within the hold (no ``difference``), a plan an earlier call made is dropped only when
    no capture was ever sent: one sent for the whole hold may still have run, and its
    answer (the webhook) must still find it, so a capture for this other amount is never
    taken as ``paid`` (:func:`mark_captured`). ``False`` when the row moved on (no longer
    this authorization, or captured meanwhile)."""
    CardHold = type(hold)
    now = timezone.now()
    changes: dict[str, Any] = {
        "requested_amount_cents": amount_cents,
        "capture_sent_at": hold.capture_sent_at or now,
        "modified": now,
    }
    if difference is not None:
        changes["difference_amount_cents"] = difference
    elif hold.capture_sent_at is None:
        changes["difference_amount_cents"] = None
    if not CardHold.objects.filter(
        pk=hold.pk,
        status=CardHold.Status.AUTHORIZED,
        stripe_payment_intent_id=hold.stripe_payment_intent_id,
        capture_sent_at=hold.capture_sent_at,
    ).update(**changes):
        return False
    hold.requested_amount_cents = amount_cents
    hold.capture_sent_at = changes["capture_sent_at"]
    hold.difference_amount_cents = changes.get(
        "difference_amount_cents", hold.difference_amount_cents
    )
    return True


def _above_live_hold(hold: "AbstractCardHold", amount_cents: int) -> bool:
    """Whether ``amount_cents`` is above an authorization that can still be captured: the
    hold is captured in full and the rest charged on top (:func:`_capture_above_hold`).
    An expired (or never-expiring, unknown) one is charged afresh instead."""
    return (
        hold.status == type(hold).Status.AUTHORIZED
        and hold.expires_at is not None
        and not _expired(hold)
        and amount_cents > hold.amount_cents
    )


def _capture_above_hold(
    hold: "AbstractCardHold",
    amount_cents: int,
    *,
    charge: Callable[..., Any],
    idempotency_key: str | None,
) -> CaptureResult:
    """``amount_cents`` is above a live hold: plan the difference on the row, capture the
    whole hold, then charge the difference (:func:`_settle_difference`).

    The plan is written before the capture is sent, so whatever records the capture
    later (this call, a retry, the webhook) knows a difference is still due and doesn't
    call the target ``paid`` yet. A capture that doesn't go through answers as
    :func:`_capture_from_hold` does: a decline is never followed by any charge, and a
    lapsed authorization is charged the full amount through ``charge``."""
    if not _ask_capture(hold, amount_cents, difference=amount_cents - hold.amount_cents):
        return CaptureResult(CaptureStatus.IN_PROGRESS)
    captured = _capture_from_hold(
        hold, hold.amount_cents, charge=charge, idempotency_key=idempotency_key
    )
    if captured.status != CaptureStatus.CAPTURED:
        return captured
    hold.refresh_from_db()
    return _settle_difference(hold, amount_cents)


def _capture_from_hold(
    hold: "AbstractCardHold",
    amount_cents: int,
    *,
    charge: Callable[..., Any],
    idempotency_key: str | None,
) -> CaptureResult:
    """Capture ``amount_cents`` from a hold that covers it (:func:`_capturable`), under
    the capture claim; a lapsed authorization is charged instead. Stripe's fee for the
    capture is recorded when its balance transaction is ready (else the sweep fills it)."""
    CardHold = type(hold)
    payment_intent_id = hold.stripe_payment_intent_id
    key = idempotency_key or capture_idempotency_key(hold)
    try:
        intent = utils.get_stripe().PaymentIntent.capture(
            payment_intent_id,
            amount_to_capture=amount_cents,
            expand=FEE_EXPAND,
            idempotency_key=key,
        )
    except stripe.CardError as error:
        # Blocked first: a retry after a release that didn't go through (an expired hold,
        # say) must not charge instead.
        _block_charge(hold.pk, CardHold.ChargeBlock.DECLINED)
        try:
            _release_for_charge(hold, CardHold.ReleaseReason.DECLINED)
        except stripe.StripeError:
            logger.warning("Couldn't release declined card hold %s", hold.pk, exc_info=True)
        return CaptureResult(CaptureStatus.DECLINED, error=error)
    except stripe.IdempotencyError as error:
        # The key was used with other parameters (another amount, another PaymentIntent):
        # Stripe ran nothing for this request.
        logger.warning("Capture of card hold %s refused: key %s reused", hold.pk, key)
        return CaptureResult(CaptureStatus.NOT_CAPTURED, error=error)
    except stripe.InvalidRequestError as error:
        status = payment_intent_status_of(error, payment_intent_id)
        if status == "succeeded":
            # Captured already (this attempt, answered earlier).
            intent = retrieve_payment_intent(payment_intent_id)
        elif getattr(error, "code", None) in LAPSED_AUTHORIZATION_CODES or (
            status == "canceled"
            and _cancelled_by_stripe_or_us(
                error, payment_intent_id, sent_before=_cancel_was_sent(hold.pk, payment_intent_id)
            )
        ):
            # The authorization lapsed, or an earlier call of ours cancelled it to charge
            # instead: no money moved, and none can be taken from it.
            if not mark_released(
                hold.pk,
                payment_intent_id,
                confirmed=True,
                reason=CardHold.ReleaseReason.FOR_CHARGE,
                charge_key=_charge_key(hold),
            ):
                logger.warning("Card hold %s was released by another call meanwhile", hold.pk)
                return CaptureResult(CaptureStatus.NOT_CAPTURED, error=error)
            # Nothing was captured: the full amount is charged, so no difference is due.
            CardHold.objects.filter(pk=hold.pk).update(difference_amount_cents=None)
            return _charge_once(hold.pk, charge, hold.requested_amount_cents or amount_cents)
        elif status == "canceled":
            # Cancelled in Stripe by someone else, who may have charged the card instead:
            # charging on top could take the money twice, so never, nor on a retry.
            _cancelled_elsewhere(hold.pk, payment_intent_id)
            return CaptureResult(CaptureStatus.NOT_CAPTURED, error=error)
        else:
            raise
    if stripe_field(intent, "status") != "succeeded":
        return CaptureResult(CaptureStatus.NOT_CAPTURED, payment_intent=intent)
    mark_captured(
        hold.pk,
        amount_cents=stripe_field(intent, "amount_received") or amount_cents,
        payment_intent_id=payment_intent_id,
    )
    _store_fee(hold.pk, "capture_fee_cents", intent)
    return _captured(intent, amount_cents)

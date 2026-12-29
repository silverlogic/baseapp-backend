"""Charging the full amount once, through the project's ``charge``, when the hold can't be
captured."""

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import stripe
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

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
    CHARGE_KEY_TTL,
    TERMINAL_INTENT_STATUSES,
    CaptureResult,
    CaptureStatus,
    _captured,
    _ForCharge,
    _holds,
    logger,
)
from .releasing import (
    _block_charge,
    _release_for_charge,
)
from .state import (
    _release_scheduled,
    _set_payment_status,
    _store_fee,
)
from .stripe_api import (
    charge_idempotency_key,
    retrieve_payment_intent,
)
from .targets import (
    _registered,
    _why_not_holdable,
)


def _charge_key(hold: "AbstractCardHold") -> str:
    return charge_idempotency_key(hold.pk, hold.charge_generation)


def _charge_released(
    hold: "AbstractCardHold", charge: Callable[..., Any], amount_cents: int
) -> CaptureResult:
    """A ``released`` hold with no charge claim. Only one released to go back to
    ``scheduled`` (``rescheduled``, ``not_holdable``), its cancel confirmed, is charged
    (nothing of ours is held, and nobody else charged); while the cancel is unconfirmed
    (the authorization may still be live), ``in_progress``. Any other release happened outside this
    call, which may have charged: ``not_captured``."""
    CardHold = type(hold)
    Reason = CardHold.ReleaseReason
    if hold.release_reason in CardHold.BACK_TO_SCHEDULED_REASONS:
        if hold.release_confirmed_at is None:
            return CaptureResult(CaptureStatus.IN_PROGRESS)
        now = timezone.now()
        claimed = CardHold.objects.filter(
            pk=hold.pk,
            status=CardHold.Status.RELEASED,
            release_reason=hold.release_reason,
            release_confirmed_at__isnull=False,
            charge_key="",
        ).update(
            release_reason=Reason.FOR_CHARGE,
            charge_key=_charge_key(hold),
            charge_claimed_at=now,
            modified=now,
        )
        if not claimed:
            return CaptureResult(CaptureStatus.IN_PROGRESS)
        return _charge_once(hold.pk, charge, amount_cents)
    if hold.release_reason == Reason.FOR_CHARGE:
        logger.warning(
            "Card hold %s was released for a charge made outside capture(); not charging",
            hold.pk,
        )
    else:
        logger.warning(
            "Card hold %s was released (%s) outside capture(); not charging",
            hold.pk,
            hold.release_reason or "no reason",
        )
    return CaptureResult(CaptureStatus.NOT_CAPTURED)


def _charge_instead(
    hold: "AbstractCardHold", amount_cents: int, charge: Callable[..., Any]
) -> CaptureResult:
    """The hold can't cover the amount (or never held anything): release it, then charge
    once, or say why not.

    A ``scheduled`` hold or a ``saved`` card is released first with no Stripe call
    (``in_progress`` while a placement is under way, which could still authorize). A
    failed hold staff kept holds nothing. An open hold is cancelled in Stripe first, and
    charged only when this call released it (:func:`_release_for_charge`). Each claims
    the charge (``charge_key``) in the statement that settles the hold.
    """
    CardHold = type(hold)
    charge_key = _charge_key(hold)
    if hold.status == CardHold.Status.FAILED:
        now = timezone.now()
        if not CardHold.objects.filter(
            pk=hold.pk, status=CardHold.Status.FAILED, kept_at__isnull=False, charge_key=""
        ).update(charge_key=charge_key, charge_claimed_at=now, modified=now):
            return CaptureResult(CaptureStatus.NOT_CAPTURED)
        return _charge_once(hold.pk, charge, amount_cents)
    if hold.status in CardHold.UNPLACED_STATUSES:
        if not _release_scheduled(
            hold.pk, CardHold.ReleaseReason.FOR_CHARGE, charge_key=charge_key
        ):
            return CaptureResult(CaptureStatus.IN_PROGRESS)
        return _charge_once(hold.pk, charge, amount_cents)
    outcome, detail = _release_for_charge(
        hold, CardHold.ReleaseReason.FOR_CHARGE, charge_key=charge_key
    )
    if outcome == _ForCharge.CAPTURED:
        return _captured(detail, amount_cents)
    if outcome == _ForCharge.REFUSED:
        return CaptureResult(CaptureStatus.NOT_CAPTURED, error=detail)
    if outcome == _ForCharge.ELSEWHERE:
        return CaptureResult(CaptureStatus.NOT_CAPTURED, error=detail)
    return _charge_once(hold.pk, charge, amount_cents)


def _charge_once(
    card_hold_id: int, charge: Callable[..., Any], amount_cents: int | None = None
) -> CaptureResult:
    """Run the project's ``charge`` at most once per hold, under the capture claim.

    ``amount_cents`` (what :func:`capture` was asked for) is recorded as
    ``charge_amount_cents`` before the charge first runs with its key, so the payment
    totals count it even when ``charge`` returns something other than a PaymentIntent; a
    resumed charge keeps the amount its key was first sent for.

    Only for a hold whose charge claim (``charge_key``, with ``charge_claimed_at``) the
    caller wrote in the statement that allowed the charge; without one nothing is
    charged. A hold already charged (``charged_at``) answers ``charged`` from the
    database, with ``charge`` ``None``, and never runs it again. A key without
    ``charged_at`` is a charge that raised or never finished: ``charge`` runs again with
    that same key, so Stripe replays the first charge instead of making a second; unless
    the claim is older than :data:`CHARGE_KEY_TTL` (Stripe may have forgotten the key),
    then it is blocked (``stale_charge``) and logged as an error: ``not_captured``.

    Only a claim whose charge got no usable answer is kept that way. One Stripe
    definitely refused (:func:`_drop_refused_charge`) answers ``declined``, and the next
    call charges again with a new key.
    """
    CardHold = _holds()
    key, claimed_at, charged_at, blocked, sent_amount, pending_intent_id = (
        CardHold.objects.filter(pk=card_hold_id)
        .values_list(
            "charge_key",
            "charge_claimed_at",
            "charged_at",
            "charge_blocked_reason",
            "charge_amount_cents",
            "charge_payment_intent_id",
        )
        .get()
    )
    if charged_at is not None:
        return CaptureResult(CaptureStatus.CHARGED)
    if not key or blocked:
        return CaptureResult(CaptureStatus.NOT_CAPTURED)
    if pending_intent_id:
        # ``charge`` returned a PaymentIntent that hadn't succeeded yet. Running it again
        # would only replay that first answer, so the PaymentIntent is read live instead.
        return _settle_charge_intent(card_hold_id, key, retrieve_payment_intent(pending_intent_id))
    if amount_cents is not None and sent_amount is not None and sent_amount != amount_cents:
        # ``charge`` gets only the key, so a retry for another amount could charge that
        # amount under the first one's key while the totals count the first. Refused
        # until the first charge settles; once Stripe refuses it, any amount is charged
        # with a new key.
        logger.warning(
            "Card hold %s: a charge of %s is unresolved with key %s; not charging %s",
            card_hold_id,
            sent_amount,
            key,
            amount_cents,
        )
        return CaptureResult(CaptureStatus.NOT_CAPTURED)
    if claimed_at is None or claimed_at < timezone.now() - CHARGE_KEY_TTL:
        _block_charge(card_hold_id, CardHold.ChargeBlock.STALE_CHARGE)
        logger.error(
            "Card hold %s: its charge (key %s, claimed %s) got no usable answer and is older"
            " than Stripe keeps the key; not re-run, as it might charge twice. Check Stripe"
            " and settle it by hand.",
            card_hold_id,
            key,
            claimed_at or "at an unknown time",
        )
        return CaptureResult(CaptureStatus.NOT_CAPTURED)
    if amount_cents is not None:
        CardHold.objects.filter(
            pk=card_hold_id, charge_key=key, charged_at__isnull=True, charge_amount_cents=None
        ).update(charge_amount_cents=amount_cents)
    try:
        result = charge(idempotency_key=key)
    except (stripe.CardError, stripe.InvalidRequestError) as error:
        if getattr(error, "http_status", None) == 409:
            raise
        _drop_refused_charge(card_hold_id, key, error)
        return CaptureResult(CaptureStatus.DECLINED, error=error)
    except stripe.IdempotencyError:
        # The key's first request may have charged: only Stripe can tell. Kept.
        logger.error(
            "Card hold %s: Stripe refused the charge key %s as reused with other parameters;"
            " the first charge with it may have run. Check Stripe.",
            card_hold_id,
            key,
        )
        raise
    payment_intent_id = _charge_intent_id(result)
    status = stripe_field(result, "status") if payment_intent_id else None
    if status is not None and status != "succeeded":
        return _settle_charge_intent(card_hold_id, key, result)
    _record_charge(card_hold_id, result)
    return CaptureResult(CaptureStatus.CHARGED, charge=result)


def _charge_intent_id(result: Any) -> str | None:
    """The PaymentIntent id the project's ``charge`` returned, if it returned one."""
    # A StripeObject is no longer a dict since stripe-python 15: checking for dict alone
    # skipped every real PaymentIntent the project's charge returned.
    payment_intent_id = (
        stripe_id(result) if isinstance(result, (dict, stripe.StripeObject)) else None
    )
    if payment_intent_id and str(payment_intent_id).startswith("pi_"):
        return str(payment_intent_id)
    return None


def _settle_charge_intent(card_hold_id: int, key: str, payment_intent: Any) -> CaptureResult:
    """The full charge's PaymentIntent, as it is now. ``succeeded``: recorded, ``charged``.
    Refused for good (``requires_payment_method``, ``canceled``): the claim is dropped,
    ``declined``, and the next call charges with a new key. Anything else (``processing``,
    ``requires_action``) isn't paid yet: its id is kept on the claim, nothing is marked
    paid, and ``in_progress`` until a later call reads it settled."""
    status = stripe_field(payment_intent, "status")
    if status == "succeeded":
        _record_charge(card_hold_id, payment_intent)
        return CaptureResult(CaptureStatus.CHARGED, charge=payment_intent)
    if status in TERMINAL_INTENT_STATUSES:
        _drop_refused_charge(card_hold_id, key, RuntimeError(f"PaymentIntent {status}"))
        return CaptureResult(CaptureStatus.DECLINED, charge=payment_intent)
    _holds().objects.filter(pk=card_hold_id, charge_key=key, charged_at__isnull=True).update(
        charge_payment_intent_id=stripe_id(payment_intent), modified=timezone.now()
    )
    logger.info(
        "Card hold %s: the charge's PaymentIntent %s is %s; not paid yet",
        card_hold_id,
        stripe_id(payment_intent),
        status,
    )
    return CaptureResult(CaptureStatus.IN_PROGRESS, charge=payment_intent)


def _record_charge(card_hold_id: int, result: Any) -> None:
    """The project's ``charge`` returned: record ``charged_at`` and, when it returned the
    PaymentIntent, its id, amount (else the amount asked stays, recorded at claim time)
    and (when its balance transaction was expanded) Stripe's fee; the target is ``paid``.
    Without a fee, the sweep reads it later.

    The payment fields and ``paid`` are written in one transaction: a worker stopping
    between them would leave a charge that answers ``charged`` from ``charged_at`` with
    the target never moved to ``paid``. The fee is stored after it, on its own."""
    CardHold = _holds()
    changes: dict[str, Any] = {"charged_at": timezone.now()}
    payment_intent_id = _charge_intent_id(result)
    if payment_intent_id:
        changes["charge_payment_intent_id"] = payment_intent_id
        amount = stripe_field(result, "amount_received") or stripe_field(result, "amount")
        if amount is not None:
            changes["charge_amount_cents"] = amount
    with transaction.atomic():
        CardHold.objects.filter(pk=card_hold_id, charged_at__isnull=True).update(**changes)
        _set_payment_status(
            card_hold_id,
            CardHold.PaymentStatus.PAID,
            (CardHold.PaymentStatus.UNPAID,),
            q=Q(charged_at__isnull=False),
        )
    if payment_intent_id:
        _store_fee(card_hold_id, "charge_fee_cents", result)


def _drop_refused_charge(card_hold_id: int, key: str, error: Exception) -> None:
    """Stripe definitely refused the charge claimed with ``key``: nothing was taken. The
    claim is dropped and ``charge_generation`` bumped in one statement, so the next
    :func:`capture` charges with a new key instead of Stripe replaying this refusal (it
    saves the first answer for the key, errors included, for 24 hours)."""
    _holds().objects.filter(pk=card_hold_id, charge_key=key, charged_at__isnull=True).update(
        charge_key="",
        charge_claimed_at=None,
        charge_amount_cents=None,
        charge_payment_intent_id=None,
        charge_generation=F("charge_generation") + 1,
        modified=timezone.now(),
    )
    logger.warning(
        "Card hold %s: the charge with key %s was refused (%s); the next capture() charges"
        " with a new key",
        card_hold_id,
        key,
        type(error).__name__,
    )


def _charge_again(
    hold: "AbstractCardHold", charge: Callable[..., Any], amount_cents: int
) -> CaptureResult:
    """A hold whose last charge Stripe refused (``charge_generation``): it was settled for
    that charge then, so nothing of ours is held. The charge is claimed again, with the
    next key, in a conditional UPDATE (``in_progress`` when the row moved on).

    The refused charge settled the hold, so :func:`release` and the sweep no longer touch
    it when its target is cancelled: the target is re-checked here, under its lock and
    then the hold's, and a cancelled (or deleted) target answers ``not_captured`` with
    nothing charged."""
    CardHold = type(hold)
    # None: unlinked (its target was deleted) or no longer registered; neither is charged.
    adapter = registered[1] if (registered := _registered(hold)) is not None else None
    with transaction.atomic():
        target = adapter.lock(hold.target_document.object_id) if adapter is not None else None
        CardHold.objects.select_for_update().filter(pk=hold.pk).first()
        if (
            adapter is None
            or _why_not_holdable(adapter, target) == CardHold.ReleaseReason.CANCELLED
        ):
            logger.warning(
                "Card hold %s: its target was cancelled after a refused charge; not charging",
                hold.pk,
            )
            return CaptureResult(CaptureStatus.NOT_CAPTURED)
        now = timezone.now()
        if not CardHold.objects.filter(
            pk=hold.pk,
            charge_key="",
            charge_generation=hold.charge_generation,
            charged_at__isnull=True,
            charge_blocked_reason="",
        ).update(charge_key=_charge_key(hold), charge_claimed_at=now, modified=now):
            return CaptureResult(CaptureStatus.IN_PROGRESS)
    return _charge_once(hold.pk, charge, amount_cents)


def _nothing_due(hold: "AbstractCardHold") -> CaptureResult:
    """:func:`capture` of 0: release the hold (:func:`_release_nothing_due`) and, once it
    answers ``nothing_due``, mark the target ``paid``: nothing is owed. One conditional
    UPDATE, only from ``unpaid``, only on a ``released`` row with no charge claimed or
    taken; ``payment_status_changed`` is sent after the commit. Any other answer
    (``in_progress``, ``not_captured``) leaves it as it is. ``partially_paid`` never
    reaches here: it is only on a hold captured in full, which answers before."""
    result = _release_nothing_due(hold)
    if result.status == CaptureStatus.NOTHING_DUE:
        CardHold = type(hold)
        _set_payment_status(
            hold.pk,
            CardHold.PaymentStatus.PAID,
            (CardHold.PaymentStatus.UNPAID,),
            q=Q(status=CardHold.Status.RELEASED, charge_key="", charged_at__isnull=True),
        )
    return result


def _release_nothing_due(hold: "AbstractCardHold") -> CaptureResult:
    """:func:`capture` of 0: release the hold (``card_released``) and charge nothing.

    ``nothing_due`` once nothing of ours is held: an open hold cancelled in Stripe, a
    scheduled hold or saved card, a failed hold staff kept, a hold released to go back to
    ``scheduled`` (its cancel confirmed), or any other released hold. ``in_progress``
    while a placement, or a cancel Stripe hasn't confirmed, is under way;
    ``not_captured`` for a failed hold staff haven't decided, a release Stripe refused,
    an authorization cancelled by someone else, or one found captured."""
    CardHold = type(hold)
    Reason = CardHold.ReleaseReason
    now = timezone.now()
    if hold.status in CardHold.UNPLACED_STATUSES:
        if not _release_scheduled(hold.pk, Reason.CARD_RELEASED):
            return CaptureResult(CaptureStatus.IN_PROGRESS)
        return CaptureResult(CaptureStatus.NOTHING_DUE)
    if hold.status in CardHold.OPEN_STATUSES:
        outcome, detail = _release_for_charge(hold, Reason.CARD_RELEASED)
        if outcome == _ForCharge.CAPTURED:
            return _captured(detail, 0)
        if outcome == _ForCharge.RELEASED:
            return CaptureResult(CaptureStatus.NOTHING_DUE)
        return CaptureResult(CaptureStatus.NOT_CAPTURED, error=detail)
    if hold.status == CardHold.Status.FAILED:
        if hold.kept_at is None:
            logger.warning("Card hold %s failed and staff haven't kept it; not settled", hold.pk)
            return CaptureResult(CaptureStatus.NOT_CAPTURED)
        if not CardHold.objects.filter(
            pk=hold.pk, status=CardHold.Status.FAILED, charge_key=""
        ).update(
            status=CardHold.Status.RELEASED,
            release_reason=Reason.CARD_RELEASED,
            release_confirmed_at=now,
            modified=now,
        ):
            return CaptureResult(CaptureStatus.IN_PROGRESS)
        send_on_commit(card_hold_released, hold_id=hold.pk)
        return CaptureResult(CaptureStatus.NOTHING_DUE)
    if hold.stripe_payment_intent_id and hold.release_confirmed_at is None:
        # Released, but Stripe hasn't confirmed the cancel (one queued when the target was
        # cancelled mid-placement, say): the authorization may still be live, so nothing
        # is settled until it is.
        return CaptureResult(CaptureStatus.IN_PROGRESS)
    if hold.release_reason in CardHold.BACK_TO_SCHEDULED_REASONS:
        if hold.release_confirmed_at is None or not CardHold.objects.filter(
            pk=hold.pk,
            status=CardHold.Status.RELEASED,
            release_reason=hold.release_reason,
            release_confirmed_at__isnull=False,
            charge_key="",
        ).update(release_reason=Reason.CARD_RELEASED, modified=now):
            return CaptureResult(CaptureStatus.IN_PROGRESS)
    return CaptureResult(CaptureStatus.NOTHING_DUE)

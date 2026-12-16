"""Linking a placed hold to its target under the locks, and re-arming a released hold."""

import datetime
from collections.abc import Callable
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import stripe
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Model, Q
from django.utils import timezone

from baseapp_core.models import DocumentId

from ..hold_targets import (
    HoldTarget,
    is_cancelled,
    is_card_released,
    target_for_model,
)
from ..signals import (
    card_hold_authorized,
    card_hold_released,
    send_on_commit,
)
from ..utils import (
    Card,
    card_of,
    hold_expiry,
    stripe_field,
    stripe_id,
)

if TYPE_CHECKING:
    from ..models import AbstractCardHold
from .base import (
    HoldRefused,
    PlacementResult,
    PlacementStatus,
    _AmountChanged,
    _holds,
    _placed_status,
    _RearmPending,
    hold_on_for,
    logger,
    price,
)
from .pending import (
    abandon_hold,
    abandon_setup,
    release_on_commit,
)
from .releasing import (
    release,
)


def _lock_hold_of_payment_intent(payment_intent_id: str) -> "AbstractCardHold | None":
    """``SELECT ... FOR UPDATE`` the hold that carries ``payment_intent_id``.

    Looked up at most twice, deliberately. Under READ COMMITTED, a ``FOR UPDATE`` that
    waited on a row the lock holder then deleted returns nothing, even when that same
    transaction moved the PaymentIntent to another row: a re-arm folds the pending row
    into the target's existing hold. A second statement takes a fresh snapshot and finds
    where it went. Two lookups suffice: a PaymentIntent only ever moves once.
    """
    return _lock_hold_of_intent(stripe_payment_intent_id=payment_intent_id)


def _lock_hold_of_intent(**intent: str) -> "AbstractCardHold | None":
    """:func:`_lock_hold_of_payment_intent` for either intent column."""
    CardHold = _holds()
    for _lookup in ("first", "after a concurrent re-arm"):
        hold = CardHold.objects.select_for_update().filter(**intent).first()
        if hold is not None:
            return hold
    return None


def _complete(
    *,
    link: Callable[["AbstractCardHold"], Model] | None,
    target: Model | None,
    expected_amount_cents: int | None,
    payment_intent: Any = None,
    setup_intent: Any = None,
) -> PlacementResult:
    """Under the locks (target first, then hold), link the hold to its target.

    No Stripe call runs inside. A hold already linked returns its target and is never
    cancelled; a refusal releases the still-unlinked hold and cancels its PaymentIntent
    once the block commits; an exception rolls back, abandons the hold and is re-raised.
    With ``setup_intent`` (a card saved for later) the hold is linked ``scheduled``;
    nothing is held, so a refusal has nothing to cancel in Stripe.
    """
    CardHold = _holds()
    intent = payment_intent if payment_intent is not None else setup_intent
    payment_intent_id = stripe_id(payment_intent) if payment_intent is not None else None
    setup_intent_id = stripe_id(setup_intent) if setup_intent is not None else None
    card = card_of(stripe_field(intent, "payment_method"))
    existing = target if target is not None and target.pk is not None else None
    result = PlacementResult(PlacementStatus.DECLINED)
    try:
        with transaction.atomic():
            locked = None
            if existing is not None:
                locked = target_for_model(type(existing)).lock(existing.pk)
            if payment_intent_id is not None:
                hold = _lock_hold_of_payment_intent(payment_intent_id)
            else:
                hold = _lock_hold_of_intent(stripe_setup_intent_id=setup_intent_id)
            if hold is None:
                return result
            if hold.target_document_id is not None:
                # Placed by a concurrent call for the same intent.
                return PlacementResult(_placed_status(hold), target=hold.target, hold=hold)

            if hold.status == CardHold.Status.PENDING and _attempt_linked_elsewhere(hold):
                # The same attempt placed another target through the other kind of intent
                # (a request whose date moved in or out of the window, overlapping this
                # one): an attempt links one target, so this one is released.
                result = PlacementResult(PlacementStatus.CHANGED)
                hold.status = CardHold.Status.RELEASED
                hold.release_reason = CardHold.ReleaseReason.ABANDONED
                hold.save(update_fields=["status", "release_reason", "modified"])
                send_on_commit(card_hold_released, hold_id=hold.pk)
            elif hold.status == CardHold.Status.PENDING:
                try:
                    with transaction.atomic():
                        return _link(
                            hold,
                            payment_intent=payment_intent,
                            scheduling=setup_intent is not None,
                            card=card,
                            linked=link(hold) if link is not None else (locked or existing),
                            expected_amount_cents=expected_amount_cents,
                            locked_target=locked,
                        )
                except _RearmPending:
                    # Rolled back to the savepoint; the pending row stays, so a retry of
                    # the attempt (the same key) carries on once Stripe confirms the
                    # cancel, and the sweep releases it if nobody retries.
                    return PlacementResult(PlacementStatus.IN_PROGRESS)
                except HoldRefused as refused:
                    result = PlacementResult(PlacementStatus.REFUSED, errors=refused.errors)
                except _AmountChanged:
                    result = PlacementResult(PlacementStatus.AMOUNT_CHANGED)
                hold.status = CardHold.Status.RELEASED
                hold.release_reason = CardHold.ReleaseReason.ABANDONED
                hold.save(update_fields=["status", "release_reason", "modified"])
                send_on_commit(card_hold_released, hold_id=hold.pk)
            # Released or being released (an earlier refusal, the sweep): a replayed
            # Stripe response must not place a target on it. Unlinked under the lock, so
            # releasing it can't cancel a placed target.
            if payment_intent_id is not None:
                release_on_commit(hold.pk, claimed=True, payment_intent_id=payment_intent_id)
            elif hold.release_confirmed_at is None:
                # A saved card holds nothing: the release is confirmed as it is written.
                CardHold.objects.filter(pk=hold.pk, status=CardHold.Status.RELEASED).update(
                    release_confirmed_at=timezone.now()
                )
    except Exception:
        if payment_intent_id is not None:
            abandon_hold(payment_intent_id)
        else:
            abandon_setup(setup_intent_id)
        raise
    return result


def _attempt_linked_elsewhere(hold: "AbstractCardHold") -> bool:
    """Under the hold's lock: whether another row of its attempt is already linked. The
    customer's row is locked first, so two links of one attempt (a PaymentIntent and a
    SetupIntent each lock only their own hold) take turns and the second sees the first."""
    if hold.attempt_id is None:
        return False
    CardHold = type(hold)
    get_user_model()._default_manager.select_for_update().filter(pk=hold.customer_id).first()
    attempt = str(hold.attempt_id)
    return (
        CardHold.objects.filter(customer_id=hold.customer_id, target_document__isnull=False)
        .filter(Q(attempt_id=hold.attempt_id) | Q(previous_attempt_ids__contains=[attempt]))
        .exclude(pk=hold.pk)
        .exists()
    )


def _is_same_object(first: Model | None, second: Model | None) -> bool:
    return (
        first is not None
        and second is not None
        and first._meta.concrete_model is second._meta.concrete_model
        and first.pk == second.pk
    )


def _link(
    hold: "AbstractCardHold",
    *,
    payment_intent: Any,
    card: Card,
    linked: Model | None,
    expected_amount_cents: int | None,
    locked_target: Model | None = None,
    scheduling: bool = False,
) -> PlacementResult:
    """Re-check and re-price ``linked``, and attach the hold; raises to refuse (rolled back).

    The target must be the customer's and still able to take a hold (:func:`_holdable`).
    A target that already has a hold keeps that one row (one hold per target): a
    ``released`` one is re-armed with this authorization (:func:`_rearm`), but only when
    ``linked`` is the very object locked before the holds (``locked_target``, the
    existing target passed to placement) and the hold wasn't released to be charged
    afresh (:func:`_rearmable`). Any other previous hold refuses.

    ``scheduling`` (a card saved for later): nothing was authorized, so only the estimate
    is compared, and the hold is linked ``scheduled`` with ``hold_on`` read under the
    lock (today, when the date moved into the window meanwhile); or ``saved``, with no
    ``hold_on``, when the target's adapter doesn't use holds.

    A previous hold released but not confirmed cancelled in Stripe raises
    :class:`_RearmPending`. Another placement linking the same target first (its
    ``link`` returned an existing target it didn't lock) refuses.
    """
    if linked is None or linked.pk is None:
        raise HoldRefused()
    adapter = target_for_model(type(linked))
    owner = adapter.owner(linked)
    if owner is None or owner.pk != hold.customer_id:
        logger.warning("Card hold %s refused: its target isn't the customer's", hold.pk)
        raise HoldRefused()
    if not _holdable(adapter, linked):
        logger.warning("Card hold %s refused: its target can't take a hold now", hold.pk)
        raise HoldRefused()
    estimated, buffer, amount = price(adapter, linked, card)
    if (expected_amount_cents is not None and estimated != expected_amount_cents) or (
        not scheduling and amount != stripe_field(payment_intent, "amount")
    ):
        raise _AmountChanged()
    Status = type(hold).Status
    saving = scheduling and not adapter.uses_holds
    hold_on = hold_on_for(adapter, linked) if scheduling and not saving else None
    document = DocumentId.get_or_create_for_object(linked)
    previous = (
        type(hold)
        .objects.select_for_update()
        .filter(target_document=document)
        .exclude(pk=hold.pk)
        .first()
    )
    if previous is not None:
        if not _rearmable(previous) or not _is_same_object(linked, locked_target):
            logger.warning(
                "Card hold %s refused: its target already has hold %s (%s)",
                hold.pk,
                previous.pk,
                previous.status,
            )
            raise HoldRefused()
        if _release_unconfirmed(previous):
            logger.info(
                "Card hold %s: hold %s's cancel isn't confirmed yet; not re-armed",
                hold.pk,
                previous.pk,
            )
            raise _RearmPending()
        return _rearm(
            previous,
            hold,
            payment_intent=None if scheduling else payment_intent,
            linked=linked,
            estimated=estimated,
            buffer=buffer,
            amount=amount,
            hold_on=hold_on,
            status=Status.SAVED if saving else None,
        )

    hold.target_document = document
    hold.estimated_amount_cents = estimated
    hold.buffer_percent = buffer
    hold.amount_cents = amount
    if scheduling:
        hold.status = Status.SAVED if saving else Status.SCHEDULED
        hold.hold_on = hold_on
        _save_linked(hold)
        return PlacementResult(_placed_status(hold), target=linked, hold=hold)
    hold.status = Status.AUTHORIZED
    hold.expires_at = hold_expiry(payment_intent)
    _save_linked(hold)
    send_on_commit(card_hold_authorized, hold=hold, target=linked)
    return PlacementResult(PlacementStatus.PLACED, target=linked, hold=hold)


def _save_linked(hold: "AbstractCardHold") -> None:
    """Save a hold just linked to its target. A concurrent placement that linked another
    hold to the same target first (a ``link`` returning an existing target without
    locking it) trips the one-to-one: refused, not raised."""
    try:
        with transaction.atomic():
            hold.save()
    except IntegrityError:
        logger.warning("Card hold %s refused: its target got another hold meanwhile", hold.pk)
        raise HoldRefused() from None


def _holdable(adapter: HoldTarget, target: Model) -> bool:
    """Whether a saved target can take a hold: not cancelled, not done with the card, and
    among the adapter's ``filter_holdable`` targets."""
    one = adapter.model._default_manager.filter(pk=target.pk)
    return (
        not is_cancelled(adapter, target.pk)
        and not is_card_released(adapter, target.pk)
        and adapter.filter_holdable(one).exists()
    )


def _rearmable(hold: "AbstractCardHold") -> bool:
    """A ``released`` hold that may take a new authorization: not one released so the
    amount could be charged afresh (``for_charge``), nor one charged instead, nor a
    failed deferred hold staff cancelled (``failed_at``: a failure is final; only
    :func:`retry_failed_hold` takes a hold out of it, and clears it once the retry is
    placed or scheduled for its day), nor one released only to be scheduled again
    (``rescheduled``, ``not_holdable``: :func:`reschedule_hold` owns it).

    One whose cancel Stripe hasn't confirmed yet is rearmable, but not yet
    (:func:`_release_unconfirmed`): re-arming it would drop the only record of an
    authorization that may still be live."""
    return (
        hold.status == hold.Status.RELEASED
        and hold.release_reason
        not in (hold.ReleaseReason.FOR_CHARGE, *hold.BACK_TO_SCHEDULED_REASONS)
        and not hold.charge_key
        and hold.charged_at is None
        and hold.failed_at is None
    )


def _release_unconfirmed(hold: "AbstractCardHold") -> bool:
    """A released hold whose PaymentIntent Stripe hasn't confirmed cancelled."""
    return bool(hold.stripe_payment_intent_id) and hold.release_confirmed_at is None


def _may_hold(target: Model) -> PlacementStatus | None:
    """The early, lock-free version of the checks :func:`_link` repeats under the locks;
    ``None`` when the target may take a hold, else the answer. An unsaved target may; a
    saved one must be :func:`_holdable` and have no hold, or only a :func:`_rearmable`
    one (``refused`` otherwise).

    A rearmable hold whose cancel Stripe hasn't confirmed is released now (Stripe is
    asked; no lock is held): ``in_progress`` until Stripe confirms it.
    """
    if target.pk is None:
        return None
    if not _holdable(target_for_model(type(target)), target):
        return PlacementStatus.REFUSED
    previous = _holds().objects.for_target(target).first()
    if previous is None:
        return None
    if not _rearmable(previous):
        return PlacementStatus.REFUSED
    if _release_unconfirmed(previous) and not _confirm_release(previous):
        return PlacementStatus.IN_PROGRESS
    return None


def _confirm_release(hold: "AbstractCardHold") -> bool:
    """Ask Stripe to cancel a released hold's PaymentIntent now, so it can be re-armed;
    whether Stripe confirmed it. Any Stripe error is logged and answers ``False``."""
    try:
        release(hold.pk, claimed=True, payment_intent_id=hold.stripe_payment_intent_id)
    except stripe.StripeError:
        logger.warning("Could not confirm the release of card hold %s", hold.pk, exc_info=True)
        return False
    return (
        _holds()
        .objects.filter(
            pk=hold.pk,
            stripe_payment_intent_id=hold.stripe_payment_intent_id,
            release_confirmed_at__isnull=False,
        )
        .exists()
    )


# Copied from the new pending row onto the re-armed one.
_REARM_COPIED_FIELDS = (
    "customer_id",
    "stripe_customer_id",
    "attempt_id",
    "stripe_payment_method_id",
    "card_brand",
    "card_last4",
    "card_exp_month",
    "card_exp_year",
    "card_funding",
    "card_fingerprint",
    "currency",
)


def _rearm(
    previous: "AbstractCardHold",
    pending: "AbstractCardHold",
    *,
    payment_intent: Any,
    linked: Model,
    estimated: int,
    buffer: Decimal,
    amount: int,
    hold_on: datetime.date | None = None,
    status: str | None = None,
) -> PlacementResult:
    """Re-arm a target's ``released`` hold with a new authorization, on the same row.

    Runs under the target's lock, then the pending hold's, then ``previous``'s. The new
    authorization's pending row is folded into ``previous`` and deleted (its PaymentIntent
    id moves over; ids stay unique). The replaced PaymentIntent and attempt ids are
    appended to ``previous_payment_intent_ids`` / ``previous_attempt_ids``, so the old
    attempt still finds its target. The placement fields are reset: card, amounts,
    expiry, status, attempt, the failure, release and deferred-placement claim fields,
    and staff's retries (``retry_count`` starts again from 0).

    Only ``released`` holds are re-armed, and not one released to be charged afresh
    (:func:`_rearmable`). An open hold (``pending``, ``authorized``) or a ``captured`` one
    refuses, and so do ``failed`` and ``scheduled``: a failed hold is final, and neither
    the sweep nor a change of date may re-arm it.

    With no ``payment_intent`` (a card saved for later), the row is re-armed
    ``scheduled`` for ``hold_on`` (or ``status``: ``saved``, for an adapter that doesn't
    use holds): no PaymentIntent, no expiry, the new SetupIntent. The charge block of
    the old authorization (a declined capture) goes with it.
    """
    payment_history = list(previous.previous_payment_intent_ids or [])
    if previous.stripe_payment_intent_id:
        payment_history.append(previous.stripe_payment_intent_id)
    attempt_history = list(previous.previous_attempt_ids or [])
    if previous.attempt_id:
        attempt_history.append(str(previous.attempt_id))
    for field in _REARM_COPIED_FIELDS:
        setattr(previous, field, getattr(pending, field))
    new_payment_intent_id = pending.stripe_payment_intent_id
    new_setup_intent_id = pending.stripe_setup_intent_id
    pending.delete()  # frees its intent ids before the re-armed row takes them

    scheduling = payment_intent is None
    Status = type(previous).Status
    previous.stripe_payment_intent_id = new_payment_intent_id
    previous.stripe_setup_intent_id = new_setup_intent_id
    previous.previous_payment_intent_ids = payment_history
    previous.previous_attempt_ids = attempt_history
    previous.status = status or (Status.SCHEDULED if scheduling else Status.AUTHORIZED)
    previous.estimated_amount_cents = estimated
    previous.buffer_percent = buffer
    previous.amount_cents = amount
    previous.expires_at = None if scheduling else hold_expiry(payment_intent)
    previous.hold_on = hold_on if scheduling else None
    previous.failed_at = None
    previous.failure_code = ""
    previous.placement_key = ""
    previous.placement_amount_cents = None
    previous.placement_claimed_at = None
    previous.placement_sent_at = None
    previous.release_confirmed_at = None
    previous.release_requested_at = None
    previous.release_reason = ""
    previous.kept_at = None
    previous.kept_by = None
    # A new attempt chain: staff's retries of the old one don't count against it.
    previous.retry_count = 0
    previous.last_retried_at = None
    previous.last_retried_by = None
    previous.charge_blocked_reason = ""
    # A zero capture (or staff marking it paid outside) left the old attempt ``paid``; the
    # new authorization owes its amount again, or a charge above it would skip the
    # difference.
    previous.payment_status = type(previous).PaymentStatus.UNPAID
    previous.paid_outside_at = None
    previous.paid_outside_by = None
    # The old authorization's capture: the new one hasn't been asked to capture anything.
    previous.capture_sent_at = None
    previous.requested_amount_cents = None
    previous.difference_amount_cents = None
    previous.save()
    logger.info(
        "Card hold %s re-armed with %s (was %s)",
        previous.pk,
        new_payment_intent_id or new_setup_intent_id,
        payment_history[-1] if payment_history else None,
    )
    if scheduling:
        return PlacementResult(_placed_status(previous), target=linked, hold=previous)
    send_on_commit(card_hold_authorized, hold=previous, target=linked)
    return PlacementResult(PlacementStatus.PLACED, target=linked, hold=previous)

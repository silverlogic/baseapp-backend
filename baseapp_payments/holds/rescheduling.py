"""Following a change of the target's date."""

import datetime
from typing import TYPE_CHECKING

from django.db import transaction
from django.db.models import Model
from django.utils import timezone

from ..hold_targets import (
    HoldTarget,
    deferral_enabled,
)

if TYPE_CHECKING:
    from ..models import AbstractCardHold
from .base import (
    CAPTURE_CLAIM_TIMEOUT,
    PlacementResult,
    PlacementStatus,
    _Cancel,
    _ensure_outside_transaction,
    _holds,
    _today,
    deferred_hold_on,
    hold_on_for,
    logger,
)
from .placement import (
    place_scheduled,
)
from .settlement import (
    _CLEARED_PLACEMENT,
)
from .state import (
    _record_capture_from_stripe,
    _set_released,
    mark_released,
)
from .stripe_api import (
    _cancel_payment_intent,
)
from .targets import (
    _lock_target_and_hold,
    _registered,
    _seen,
    _why_not_holdable,
)


def reschedule(target: Model) -> PlacementResult | None:
    """Follow a change of ``target``'s date (``CARD_HOLDS_DEFERRAL_ENABLED`` only).

    Call it outside a transaction, after the new date is saved, or queue it with
    :func:`reschedule_on_commit`. Card holds don't watch the date themselves: only the
    project knows which field it is and when it changes.

    - an authorized hold whose new date is outside the window, or after its
      authorization expires, is released (``rescheduled``; Stripe is asked to cancel it)
      and the same row goes back to ``scheduled``, with its new ``hold_on`` (placed at
      once when that day has come);
    - a scheduled hold gets its new ``hold_on``; one whose date is now inside the window
      is placed off-session at once (:func:`place_scheduled`);
    - failed, kept, captured and released holds are left alone; ``None``.

    Answers ``scheduled``, ``placed``, ``declined`` (the placement failed),
    ``in_progress`` (a capture or placement is under way, or Stripe refused the cancel:
    retry), or ``None`` when nothing changed. Stripe's transient errors propagate.
    """
    if target.pk is None or not deferral_enabled():
        return None
    hold = _holds().objects.for_target(target).only("pk").first()
    return reschedule_hold(hold.pk) if hold is not None else None


def reschedule_on_commit(target: Model) -> None:
    """Queue :func:`reschedule` of ``target`` (the ``reschedule_card_hold`` task) once the
    current change commits: call it from the path that changes the target's date."""
    if target.pk is None or not deferral_enabled():
        return
    from ..tasks import reschedule_card_hold

    CardHold = _holds()
    hold_ids = (
        CardHold.objects.for_target(target)
        .filter(status__in=(CardHold.Status.AUTHORIZED, CardHold.Status.SCHEDULED))
        .values_list("pk", flat=True)
    )
    for hold_id in list(hold_ids):
        transaction.on_commit(
            lambda hold_id=hold_id: reschedule_card_hold.delay(hold_id), robust=True
        )


def reschedule_hold(card_hold_id: int) -> PlacementResult | None:
    """:func:`reschedule`, by hold id (the ``reschedule_card_hold`` task, also queued by
    the sweep for a hold left released ``rescheduled`` or ``not_holdable``).

    While ``CARD_HOLDS_DEFERRAL_ENABLED`` is off (also for a task queued before it was
    turned off), only such a released hold is carried on: its cancel finished and the
    row put back to ``scheduled``, where it waits (nothing new is placed) and
    :func:`capture` charges it on the date. Anything else is left alone."""
    _ensure_outside_transaction()
    CardHold = _holds()
    seen = _seen(card_hold_id, target_document__isnull=False)
    if seen is None:
        return None
    registered = _registered(seen)
    if registered is None:
        return None
    adapter = registered[1]
    if (
        seen.status == CardHold.Status.RELEASED
        and seen.release_reason in CardHold.BACK_TO_SCHEDULED_REASONS
    ):
        if seen.release_confirmed_at is None:
            return _cancel_rescheduled(seen, adapter, seen.stripe_payment_intent_id)
        return _back_to_scheduled(seen, adapter)
    if not deferral_enabled():
        return None
    if seen.status == CardHold.Status.SCHEDULED:
        return _reschedule_scheduled(seen, adapter)
    if seen.status == CardHold.Status.AUTHORIZED:
        return _reschedule_placed(seen, adapter)
    return None


def _reschedule_scheduled(seen: "AbstractCardHold", adapter: HoldTarget) -> PlacementResult | None:
    CardHold = _holds()
    with transaction.atomic():
        target, hold = _lock_target_and_hold(seen, adapter, status=CardHold.Status.SCHEDULED)
        if hold is None or target is None:
            return None
        if hold.placement_key:
            return PlacementResult(PlacementStatus.IN_PROGRESS, target=target, hold=hold)
        hold_on = hold_on_for(adapter, target)
        if hold.hold_on != hold_on:
            hold.hold_on = hold_on
            hold.save(update_fields=["hold_on", "modified"])
    if hold_on <= _today():
        return place_scheduled(hold.pk)
    return PlacementResult(PlacementStatus.SCHEDULED, target=target, hold=hold)


def _expires_before_date(hold: "AbstractCardHold", adapter: HoldTarget, target: Model) -> bool:
    """Whether the hold's authorization lapses before its target's date begins (in the
    project's time zone), so it can't be captured on it."""
    target_date = adapter.target_date(target)
    if target_date is None or hold.expires_at is None:
        return False
    starts = timezone.make_aware(datetime.datetime.combine(target_date, datetime.time.min))
    return hold.expires_at < starts


def _reschedule_placed(seen: "AbstractCardHold", adapter: HoldTarget) -> PlacementResult | None:
    """An authorized hold whose date left the window, or moved past the authorization's
    expiry: released ``rescheduled`` under the locks, cancelled in Stripe with no lock
    held, then scheduled again on the same row (and placed at once when its day has
    come)."""
    CardHold = _holds()
    now = timezone.now()
    with transaction.atomic():
        target, hold = _lock_target_and_hold(seen, adapter, status=CardHold.Status.AUTHORIZED)
        if hold is None or target is None:
            return None
        if deferred_hold_on(adapter, target) is None and not _expires_before_date(
            hold, adapter, target
        ):
            return None
        if hold.charge_key or (
            hold.capture_claimed_at and hold.capture_claimed_at > now - CAPTURE_CLAIM_TIMEOUT
        ):
            return PlacementResult(PlacementStatus.IN_PROGRESS, target=target, hold=hold)
        payment_intent_id = hold.stripe_payment_intent_id
        _set_released(
            hold.pk,
            CardHold.ReleaseReason.RESCHEDULED,
            stripe_payment_intent_id=payment_intent_id,
        )
    return _cancel_rescheduled(seen, adapter, payment_intent_id)


def _cancel_rescheduled(
    seen: "AbstractCardHold", adapter: HoldTarget, payment_intent_id: str | None
) -> PlacementResult | None:
    """Cancel the authorization of a hold released ``rescheduled`` or ``not_holdable``
    (no lock held), then
    schedule the row again. Stripe's transient errors propagate, leaving it released
    and unconfirmed: a retry of :func:`reschedule_hold` (or the sweep) carries on."""
    outcome, _error = _cancel_payment_intent(payment_intent_id, seen.pk)
    if outcome == _Cancel.SUCCEEDED:
        _record_capture_from_stripe(seen.pk, payment_intent_id)
        return None
    if outcome == _Cancel.REFUSED:
        # Left released and unconfirmed: the sweep re-drives the cancel, then this.
        return PlacementResult(PlacementStatus.IN_PROGRESS, hold=seen)
    mark_released(seen.pk, payment_intent_id, confirmed=True)
    return _back_to_scheduled(seen, adapter)


def _back_to_scheduled(seen: "AbstractCardHold", adapter: HoldTarget) -> PlacementResult | None:
    """A hold released ``rescheduled`` (or ``not_holdable``), its cancel confirmed: the
    same row goes back to ``scheduled`` with its new ``hold_on`` (the replaced PaymentIntent joins
    ``previous_payment_intent_ids``), and is placed at once if that day has come. With
    ``CARD_HOLDS_DEFERRAL_ENABLED`` off it goes back all the same but isn't placed:
    :func:`capture` charges it on the date."""
    CardHold = _holds()
    with transaction.atomic():
        target, hold = _lock_target_and_hold(
            seen,
            adapter,
            status=CardHold.Status.RELEASED,
            release_reason__in=CardHold.BACK_TO_SCHEDULED_REASONS,
            release_confirmed_at__isnull=False,
            charge_key="",
            charged_at__isnull=True,
        )
        if hold is None:
            return None
        reason = _why_not_holdable(adapter, target)
        if reason:
            # Cancelled or done with the card meanwhile: it stays released, for that.
            hold.release_reason = reason
            hold.save(update_fields=["release_reason", "modified"])
            return None
        history = list(hold.previous_payment_intent_ids or [])
        if hold.stripe_payment_intent_id:
            history.append(hold.stripe_payment_intent_id)
        hold.previous_payment_intent_ids = history
        hold.stripe_payment_intent_id = None
        hold.status = CardHold.Status.SCHEDULED
        hold.hold_on = hold_on_for(adapter, target)
        hold.expires_at = None
        hold.release_reason = ""
        hold.release_confirmed_at = None
        hold.release_requested_at = None
        hold.placement_claimed_at = None
        for field, value in _CLEARED_PLACEMENT.items():
            setattr(hold, field, value)
        hold.save()
    logger.info("Card hold %s rescheduled for %s", hold.pk, hold.hold_on)
    if hold.hold_on <= _today() and deferral_enabled():
        return place_scheduled(hold.pk)
    return PlacementResult(PlacementStatus.SCHEDULED, target=target, hold=hold)

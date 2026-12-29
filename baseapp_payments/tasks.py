"""Payments background work. Card holds: the release, placement, reschedule and
reconcile tasks, and the 15-minute sweep.

Every task is a no-op without a Stripe key or a concrete card hold model, and retries
are bounded.
"""

import datetime
import logging
from typing import Any

import stripe
from celery import shared_task
from django.contrib.contenttypes.models import ContentType
from django.db.models import F, Q, Subquery
from django.utils import timezone

from .models import card_holds_enabled, get_card_hold_model
from .utils import RETRYABLE_STRIPE_ERRORS, stripe_configured

logger = logging.getLogger(__name__)

RELEASE_MAX_RETRIES = 12
MAX_RETRY_COUNTDOWN = 1500
# A hold with no target this long after it was created was abandoned (the browser
# closed mid-authentication, a crash between authorizing and placing).
ORPHAN_AFTER = datetime.timedelta(minutes=30)
# A release task stamped this recently is still working (each attempt re-stamps, and the
# longest wait between attempts is MAX_RETRY_COUNTDOWN): the sweep leaves it alone.
RELEASE_IN_FLIGHT = datetime.timedelta(seconds=MAX_RETRY_COUNTDOWN + 5 * 60)
# A hold released this recently still has its own release task queued: not re-driven yet.
RELEASE_GRACE = datetime.timedelta(minutes=15)
# An unconfirmed release with no known expiry (never authorized) is re-driven this long,
# Stripe's longest online authorization.
UNCONFIRMED_WITHOUT_EXPIRY = datetime.timedelta(days=7)
# How long after a payment the sweep keeps asking Stripe for its fee (its balance
# transaction is usually there at once, rarely minutes later).
FEE_LOOKUP_WINDOW = datetime.timedelta(days=3)


def backoff_countdown(retries: int) -> int:
    """Exponential backoff from one minute, capped at 1500 s.

    Celery holds a countdown task un-acked in the worker until it runs; RabbitMQ's default
    consumer timeout is 30 minutes, past which the message is redelivered as a second,
    concurrent run. The cap stays under it.
    """
    return min(60 * 2**retries, MAX_RETRY_COUNTDOWN)


def _active() -> bool:
    if not card_holds_enabled():
        return False
    if not stripe_configured():
        logger.debug("Stripe isn't configured; card hold task skipped")
        return False
    return True


def _enqueue(task: Any, card_hold_id: int, **kwargs: Any) -> bool:
    """Queue one task for one hold; a broker error is logged and skipped, so one failure
    never stops the rest of a sweep. The hold still needs it, so a later sweep queues it
    again."""
    try:
        task.delay(card_hold_id, **kwargs)
    except Exception:
        logger.exception("Could not queue %s for card hold %s", task.name, card_hold_id)
        return False
    return True


def _enqueue_release(card_hold_id: int, **kwargs: Any) -> bool:
    return _enqueue(release_card_hold, card_hold_id, **kwargs)


@shared_task(bind=True)
def release_card_hold(
    self,
    card_hold_id: int,
    claimed: bool = False,
    card_released: bool = False,
    payment_intent_id: str | None = None,
) -> None:
    """Cancel a hold's PaymentIntent in Stripe and mark it released (see ``release``).

    Each attempt stamps the hold as in flight, so the sweep doesn't queue a duplicate
    while this task works or waits to retry. Retries connection, API and rate-limit
    errors with exponential backoff, up to 12 times; after that, and whenever the task
    ends, the stamp is cleared, and the sweep re-drives the hold if it still needs it:
    an open hold on a cancelled target, or a ``released`` one Stripe hasn't confirmed.
    """
    if not _active():
        return
    from .holds import clear_release_in_flight, mark_release_in_flight, release

    mark_release_in_flight(card_hold_id)
    try:
        release(
            card_hold_id,
            claimed=claimed,
            card_released=card_released,
            payment_intent_id=payment_intent_id,
        )
    except RETRYABLE_STRIPE_ERRORS as error:
        if self.request.retries >= RELEASE_MAX_RETRIES:
            logger.error("Gave up releasing card hold %s; the sweep will retry", card_hold_id)
            clear_release_in_flight(card_hold_id)
            return
        raise self.retry(
            exc=error,
            args=[card_hold_id],
            kwargs={
                "claimed": claimed,
                "card_released": card_released,
                "payment_intent_id": payment_intent_id,
            },
            countdown=backoff_countdown(self.request.retries),
            max_retries=RELEASE_MAX_RETRIES,
        )
    except Exception:
        clear_release_in_flight(card_hold_id)
        raise
    clear_release_in_flight(card_hold_id)


@shared_task
def place_card_hold(card_hold_id: int) -> None:
    """Place one due scheduled hold off-session (``holds.place_scheduled``). Not retried
    here: the hold's claim makes a redelivered or duplicate task a no-op, and a hold
    left scheduled (no usable answer from Stripe) is queued again by the next sweep,
    which retries it with the same idempotency key."""
    if not _active():
        return
    from .holds import place_scheduled

    place_scheduled(card_hold_id)


@shared_task(bind=True)
def reschedule_card_hold(self, card_hold_id: int) -> None:
    """Follow a change of the hold's target's date (``holds.reschedule_hold``), or put a
    hold released ``rescheduled`` / ``not_holdable`` back to ``scheduled``.

    Retried with exponential backoff, up to 12 times, on Stripe's transient errors and
    while a capture or placement of the hold is under way. A hold released
    ``rescheduled`` and left there is picked up by the sweep.
    """
    if not _active():
        return
    from .holds import PlacementStatus, reschedule_hold

    try:
        result = reschedule_hold(card_hold_id)
    except RETRYABLE_STRIPE_ERRORS as error:
        result, retry_error = None, error
    else:
        retry_error = None
    if retry_error is None and (result is None or result.status != PlacementStatus.IN_PROGRESS):
        return
    if self.request.retries >= RELEASE_MAX_RETRIES:
        logger.error("Gave up rescheduling card hold %s", card_hold_id)
        return
    raise self.retry(
        exc=retry_error,
        args=[card_hold_id],
        countdown=backoff_countdown(self.request.retries),
        max_retries=RELEASE_MAX_RETRIES,
    )


@shared_task(bind=True)
def reconcile_card_hold(self, card_hold_id: int, payment_intent_id: str | None = None) -> None:
    """Reconcile a hold with Stripe.

    With ``payment_intent_id`` (queued by the Stripe webhook for a PaymentIntent whose
    metadata names this hold): record what that PaymentIntent is now
    (``holds.reconcile_payment_intent``). Without (queued by the sweep): close an
    on-session create that got no usable answer for 23 hours, cancelling what a lookup
    finds (``holds.reconcile_stale_send``). Stripe's transient errors are retried with
    exponential backoff, up to 12 times; then a new run is queued for later, so the work
    is never dropped while Stripe is unreachable.
    """
    if not _active():
        return
    from .holds import reconcile_payment_intent, reconcile_stale_send

    try:
        if payment_intent_id is None:
            reconcile_stale_send(card_hold_id)
        else:
            reconcile_payment_intent(card_hold_id, payment_intent_id)
    except RETRYABLE_STRIPE_ERRORS as error:
        if self.request.retries >= RELEASE_MAX_RETRIES:
            # The webhook already answered 200, so Stripe won't send the event again, and
            # no sweep picks up an authorized hold on an active target: dropping this would
            # leave a hold Stripe captured recorded as ``authorized``. A new run starts
            # later, and keeps doing so until Stripe answers.
            logger.error(
                "Still can't reconcile card hold %s with Stripe; trying again later",
                card_hold_id,
            )
            _reconcile_later(card_hold_id, payment_intent_id)
            return
        raise self.retry(
            exc=error,
            args=[card_hold_id],
            kwargs={"payment_intent_id": payment_intent_id},
            countdown=backoff_countdown(self.request.retries),
            max_retries=RELEASE_MAX_RETRIES,
        )


def _reconcile_later(card_hold_id: int, payment_intent_id: str | None) -> None:
    """Queue a new :func:`reconcile_card_hold` run, starting its retries over, after the
    longest backoff."""
    try:
        reconcile_card_hold.apply_async(
            args=[card_hold_id],
            kwargs={"payment_intent_id": payment_intent_id},
            countdown=MAX_RETRY_COUNTDOWN,
        )
    except Exception:
        logger.exception("Could not queue reconcile_card_hold for %s again", card_hold_id)


@shared_task
def record_card_hold_fees(card_hold_id: int) -> None:
    """Fill in Stripe's fee for the payments of one hold whose balance transaction wasn't
    ready when they were taken (``holds.record_fees``; queued by the sweep). Not retried
    here: the sweep queues it again while a fee is missing."""
    if not _active():
        return
    from .holds import record_fees

    try:
        record_fees(card_hold_id)
    except RETRYABLE_STRIPE_ERRORS:
        logger.warning("Could not read card hold %s's fees; the sweep retries", card_hold_id)


@shared_task
def charge_card_hold_difference(card_hold_id: int) -> None:
    """Charge the difference still due above a hold captured in full, once its
    ``capture()`` stopped coming back (``holds.charge_due_difference``; queued by the
    sweep). Not retried here: Stripe's errors keep the claim and its key, and the sweep
    queues it again."""
    if not _active():
        return
    from .holds import charge_due_difference

    try:
        charge_due_difference(card_hold_id)
    except stripe.StripeError:
        logger.warning(
            "Could not charge card hold %s's difference; the sweep retries",
            card_hold_id,
            exc_info=True,
        )


@shared_task
def record_card_hold_capture(card_hold_id: int) -> None:
    """Fill in the amount of a hold recorded ``captured`` without it, from Stripe
    (``holds.record_captured_amount``; queued by the sweep), so its payment status can be
    settled. Not retried here: the sweep queues it again while the amount is missing."""
    if not _active():
        return
    from .holds import record_captured_amount

    try:
        record_captured_amount(card_hold_id)
    except stripe.StripeError:
        logger.warning(
            "Could not read card hold %s's captured amount; the sweep retries",
            card_hold_id,
            exc_info=True,
        )


@shared_task
def sweep_card_holds() -> None:
    """Release what nothing else will (Celery beat, every 15 minutes):

    - open holds with no target, created over 30 minutes ago, each claimed first so a
      hold linked since the listing is skipped;
    - ``released`` holds whose cancel Stripe hasn't confirmed (a task that ran out of
      retries, or that the broker never got), until the authorization expires;
    - open holds whose target is cancelled (a release that ran out of retries);
    - open holds whose target is done with the card, unless a charge may be in flight
      (re-checked under the lock by the release task);
    - stray authorizations (a lost answer's, found by a webhook or a lookup) whose
      cancel Stripe hasn't confirmed.

    It also queues ``record_card_hold_fees`` for a payment taken in the last 3 days whose
    fee isn't recorded yet (Stripe hadn't made its balance transaction), and
    ``charge_card_hold_difference`` for a hold captured in full whose difference is still
    due and was never refused, when no capture or difference claim is live on it (its
    ``capture()`` stopped coming back), its amount is the one the last ``capture()``
    asked, and its target wasn't found cancelled (``charge_blocked_reason``). A hold
    recorded ``captured`` without its amount (Stripe couldn't be read then) gets
    ``record_card_hold_capture``, which reads it from Stripe.

    An on-session create whose answer was lost (a ``pending`` row with a
    ``placement_key`` and no PaymentIntent) isn't an orphan: once its key is 23 hours
    old (``PLACEMENT_KEY_TTL``) it is queued to ``reconcile_card_hold`` instead.

    Scheduled holds and saved cards count as open here: on a cancelled target, or one
    done with the card, they are released with no Stripe call. Whatever the setting, it
    queues ``place_card_hold`` for every scheduled hold whose last placement had no
    usable answer (``placement_key``), so Stripe replays it with the same key, including
    one whose target was deleted since (what comes back is cancelled). With
    ``CARD_HOLDS_DEFERRAL_ENABLED`` it also queues ``place_card_hold`` for every
    scheduled hold whose day has come and whose target is still holdable
    (``filter_holdable``), unless a live claim is on it. Whatever the setting, it queues
    ``reschedule_card_hold`` for a hold released ``rescheduled`` or ``not_holdable`` and
    left there, once its cancel is confirmed, so it goes back to ``scheduled`` (with the
    setting off it isn't placed then: ``capture()`` charges it on the date).

    A hold a release task is working on (stamped within the last 30 minutes) is
    skipped, so retries waiting out their backoff aren't duplicated every 15 minutes.
    A broker error queuing one hold doesn't stop the others.
    """
    if not _active():
        return
    from .hold_targets import deferral_enabled, get_targets
    from .holds import (
        CAPTURE_CLAIM_TIMEOUT,
        PLACEMENT_CLAIM_TIMEOUT,
        PLACEMENT_KEY_TTL,
        claim_orphan,
    )

    now = timezone.now()
    CardHold = get_card_hold_model()
    not_in_flight = CardHold.objects.filter(
        Q(release_requested_at__isnull=True) | Q(release_requested_at__lt=now - RELEASE_IN_FLIGHT)
    )
    open_holds = not_in_flight.filter(status__in=CardHold.OPEN_STATUSES)
    # A scheduled hold being placed is settled by its placement, not released here.
    releasable = not_in_flight.filter(
        Q(status__in=CardHold.OPEN_STATUSES)
        | Q(status__in=CardHold.UNPLACED_STATUSES, placement_key="")
    )

    # A row whose create is unanswered is reconciled below, never released blind.
    orphaned = (
        open_holds.filter(target_document__isnull=True, created__lt=now - ORPHAN_AFTER)
        .filter(Q(placement_key="") | Q(stripe_payment_intent_id__isnull=False))
        .values_list("pk", "stripe_payment_intent_id")
    )
    for hold_id, payment_intent_id in list(orphaned):
        if claim_orphan(hold_id):
            _enqueue_release(hold_id, claimed=True, payment_intent_id=payment_intent_id)

    unconfirmed = (
        not_in_flight.filter(
            status=CardHold.Status.RELEASED,
            release_confirmed_at__isnull=True,
            stripe_payment_intent_id__isnull=False,
            modified__lt=now - RELEASE_GRACE,
        )
        .filter(
            Q(expires_at__gt=now)
            # Expiry isn't confirmation (Stripe may report it captured), and these rows only
            # go back to ``scheduled`` once Stripe confirms the cancel: kept checking.
            | Q(release_reason__in=CardHold.BACK_TO_SCHEDULED_REASONS)
            | Q(expires_at__isnull=True, created__gt=now - UNCONFIRMED_WITHOUT_EXPIRY)
        )
        .values_list("pk", "stripe_payment_intent_id")
    )
    for hold_id, payment_intent_id in list(unconfirmed):
        _enqueue_release(hold_id, claimed=True, payment_intent_id=payment_intent_id)

    strays = (
        not_in_flight.exclude(stray_payment_intent_ids=[])
        .filter(modified__lt=now - RELEASE_GRACE)
        .values_list("pk", "stray_payment_intent_ids")
    )
    for hold_id, payment_intent_ids in list(strays):
        for payment_intent_id in payment_intent_ids:
            _enqueue_release(hold_id, claimed=True, payment_intent_id=payment_intent_id)

    stale_sends = (
        CardHold.objects.filter(
            status=CardHold.Status.PENDING,
            target_document__isnull=True,
            stripe_payment_intent_id__isnull=True,
            placement_sent_at__lt=now - PLACEMENT_KEY_TTL,
        )
        .exclude(placement_key="")
        .filter(
            Q(placement_claimed_at__isnull=True)
            | Q(placement_claimed_at__lt=now - PLACEMENT_CLAIM_TIMEOUT)
        )
        .values_list("pk", flat=True)
    )
    for hold_id in list(stale_sends):
        _enqueue(reconcile_card_hold, hold_id)

    since = now - FEE_LOOKUP_WINDOW
    fees_due = (
        CardHold.objects.filter(modified__lt=now - RELEASE_GRACE)
        .filter(
            Q(status=CardHold.Status.CAPTURED, captured_at__gt=since, capture_fee_cents=None)
            | Q(difference_charged_at__gt=since, difference_fee_cents=None)
            | Q(
                charged_at__gt=since,
                charge_payment_intent_id__isnull=False,
                charge_fee_cents=None,
            )
        )
        .values_list("pk", flat=True)
    )
    for hold_id in list(fees_due):
        _enqueue(record_card_hold_fees, hold_id)

    unclaimed_since = now - CAPTURE_CLAIM_TIMEOUT
    # A capture recorded without its amount: read from Stripe, so it can be settled. Bounded
    # like the fees: one Stripe never answers for (unreadable, or never `succeeded`) is left
    # for staff to reconcile after FEE_LOOKUP_WINDOW instead of being re-queued forever.
    amounts_missing = (
        CardHold.objects.filter(
            status=CardHold.Status.CAPTURED,
            captured_amount_cents__isnull=True,
            stripe_payment_intent_id__isnull=False,
            captured_at__lt=unclaimed_since,
            captured_at__gt=since,
        )
        .filter(Q(capture_claimed_at__isnull=True) | Q(capture_claimed_at__lt=unclaimed_since))
        .values_list("pk", flat=True)
    )
    for hold_id in list(amounts_missing):
        _enqueue(record_card_hold_capture, hold_id)

    differences_due = (
        CardHold.objects.filter(
            status=CardHold.Status.CAPTURED,
            difference_amount_cents__isnull=False,
            difference_charged_at__isnull=True,
            payment_status=CardHold.PaymentStatus.UNPAID,
            captured_at__lt=unclaimed_since,
            captured_amount_cents__isnull=False,
            charge_blocked_reason="",
        )
        .filter(Q(capture_claimed_at__isnull=True) | Q(capture_claimed_at__lt=unclaimed_since))
        .filter(Q(difference_key="") | Q(difference_claimed_at__lt=unclaimed_since))
        .filter(
            Q(requested_amount_cents__isnull=True)
            | Q(requested_amount_cents=F("captured_amount_cents") + F("difference_amount_cents"))
        )
        .values_list("pk", flat=True)
    )
    for hold_id in list(differences_due):
        _enqueue(charge_card_hold_difference, hold_id)

    for model, adapter in get_targets().items():
        everything = model._default_manager.all()
        on_model = releasable.filter(
            target_document__content_type=ContentType.objects.get_for_model(model)
        )
        cancelled = on_model.filter(
            target_document__object_id__in=Subquery(
                adapter.filter_cancelled(everything).values("pk")
            )
        ).values_list("pk", flat=True)
        cancelled_ids = list(cancelled)
        for hold_id in cancelled_ids:
            _enqueue_release(hold_id)

        card_released = (
            on_model.filter(
                target_document__object_id__in=Subquery(
                    adapter.filter_card_released(everything).values("pk")
                )
            )
            .exclude(pk__in=cancelled_ids)
            .values_list("pk", "target_document__object_id")
        )
        rows = list(card_released)
        targets = model._default_manager.in_bulk([object_id for _pk, object_id in rows])
        for hold_id, object_id in rows:
            target = targets.get(object_id)
            if target is not None and adapter.charge_may_be_in_flight(target):
                continue
            _enqueue_release(hold_id, card_released=True)

    unclaimed = CardHold.objects.filter(status=CardHold.Status.SCHEDULED).filter(
        Q(placement_claimed_at__isnull=True)
        | Q(placement_claimed_at__lt=now - PLACEMENT_CLAIM_TIMEOUT)
    )
    # Finishing a placement already sent to Stripe is settling it, not placing anew, so
    # it runs with deferral off too, and for a hold whose target is gone (unlinked).
    unsettled = unclaimed.exclude(placement_key="").values_list("pk", flat=True)
    for hold_id in list(unsettled):
        _enqueue(place_card_hold, hold_id)

    if deferral_enabled():
        _sweep_scheduled(CardHold, unclaimed.filter(placement_key=""))

    # Back to scheduled whatever the setting: the flag stops new placements only, and
    # with it off the row then waits for capture() to charge it.
    stranded = CardHold.objects.filter(
        status=CardHold.Status.RELEASED,
        release_reason__in=CardHold.BACK_TO_SCHEDULED_REASONS,
        release_confirmed_at__isnull=False,
        target_document__isnull=False,
    ).values_list("pk", flat=True)
    for hold_id in list(stranded):
        _enqueue(reschedule_card_hold, hold_id)


def _sweep_scheduled(CardHold: Any, unclaimed: Any) -> None:
    """Queue the placement of due scheduled holds."""
    from .hold_targets import get_targets

    today = timezone.localdate()
    for model, adapter in get_targets().items():
        everything = model._default_manager.all()
        holdable = adapter.filter_holdable(everything).exclude(
            pk__in=Subquery(adapter.filter_cancelled(everything).values("pk"))
        )
        due = unclaimed.filter(
            target_document__content_type=ContentType.objects.get_for_model(model),
            hold_on__lte=today,
            target_document__object_id__in=Subquery(holdable.values("pk")),
        ).values_list("pk", flat=True)
        for hold_id in list(due):
            _enqueue(place_card_hold, hold_id)

"""Staff decisions on a failed hold: keeping it, cancelling it or retrying it."""

import datetime
import enum
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from django.db import transaction
from django.db.models import F, Model
from django.utils import timezone

from .. import utils
from ..hold_targets import (
    HoldTarget,
    max_retries,
)
from ..signals import (
    card_hold_released,
    card_hold_retried,
    send_on_commit,
)

if TYPE_CHECKING:
    from django.contrib.auth.base_user import AbstractBaseUser

    from ..models import AbstractCardHold
from .base import (
    PlacementResult,
    PlacementStatus,
    _ensure_outside_transaction,
    _holds,
    charged_later,
    deferred_hold_on,
    logger,
    price,
)
from .settlement import (
    _CLEARED_PLACEMENT,
    _create_off_session,
    _PlacementClaim,
    _settle_placement,
)
from .stripe_api import (
    scheduled_idempotency_key,
)
from .targets import (
    _card_of_hold,
    _lock_target_and_hold,
    _registered,
    _seen,
    _why_not_holdable,
)


def _decide_failed(
    card_hold_id: int,
    decide: Callable[["AbstractCardHold", Model | None, Any], None],
    *,
    needs_adapter: bool = False,
) -> bool:
    """Run ``decide(hold, target, adapter)`` on a failed hold staff haven't kept, under
    the target's lock and then the hold's; whether it ran. No Stripe call.
    ``needs_adapter``: refuse (``False``, logged) a hold linked to a target model that
    is no longer registered, whose target nothing could act on."""
    CardHold = _holds()
    filters = {"status": CardHold.Status.FAILED, "kept_at__isnull": True}
    seen = _seen(card_hold_id, **filters)
    if seen is None:
        return False
    registered = _registered(seen)
    if needs_adapter and seen.target_document_id is not None and registered is None:
        logger.error(
            "Card hold %s: its target model isn't registered; the target can't be cancelled",
            seen.pk,
        )
        return False
    adapter = registered[1] if registered is not None else None
    with transaction.atomic():
        target, hold = _lock_target_and_hold(seen, adapter, **filters)
        if hold is None:
            return False
        decide(hold, target, adapter)
    return True


def keep_failed_hold(card_hold_id: int, actor: "AbstractBaseUser | None" = None) -> bool:
    """Staff keep the target of a failed hold: ``kept_at`` / ``kept_by`` are set, and the
    target later closes like one with no hold (:func:`capture` charges afresh, once).
    Only a ``failed`` hold not kept yet; kept is final. Whether it was kept."""

    def keep(hold: "AbstractCardHold", target: Model | None, adapter: Any) -> None:
        hold.kept_at = timezone.now()
        hold.kept_by = actor if getattr(actor, "is_authenticated", False) else None
        hold.save(update_fields=["kept_at", "kept_by", "modified"])

    return _decide_failed(card_hold_id, keep)


def cancel_failed_hold(card_hold_id: int, actor: "AbstractBaseUser | None" = None) -> bool:
    """Staff cancel the target of a failed hold: the adapter's ``cancel(target, actor)``
    runs under the locks, and the hold is ``released`` (``cancelled``, confirmed: nothing
    was held). Nothing is charged. Only a ``failed`` hold not kept; whether it ran. The
    hold stays failed for good (``failed_at``): it is never re-armed. A hold whose target
    model is no longer registered is refused (``False``, logged): its target can't be
    cancelled."""

    def cancel(hold: "AbstractCardHold", target: Model | None, adapter: Any) -> None:
        if target is not None:
            adapter.cancel(target, actor)
        CardHold = type(hold)
        hold.status = CardHold.Status.RELEASED
        hold.release_reason = CardHold.ReleaseReason.CANCELLED
        hold.release_confirmed_at = timezone.now()
        hold.save(update_fields=["status", "release_reason", "release_confirmed_at", "modified"])
        send_on_commit(card_hold_released, hold_id=hold.pk)

    return _decide_failed(card_hold_id, cancel, needs_adapter=True)


class RetryRefusal(str, enum.Enum):
    """Why :func:`retry_failed_hold` placed nothing (no Stripe call was made).

    - ``not_failed``: the hold isn't ``failed``, or staff kept or cancelled it;
    - ``no_retries_left``: ``CARD_HOLDS_MAX_RETRIES`` reached (or set to 0);
    - ``date_passed``: the target has no date after today: charge it directly;
    - ``not_holdable``: the target is gone, cancelled, done with the card, outside
      ``filter_holdable``, of a model no longer registered, or priced at nothing;
    - ``unavailable``: no Stripe key is configured.
    """

    NOT_FAILED = "not_failed"
    NO_RETRIES_LEFT = "no_retries_left"
    DATE_PASSED = "date_passed"
    NOT_HOLDABLE = "not_holdable"
    UNAVAILABLE = "unavailable"


@dataclass
class RetryResult(PlacementResult):
    """A :class:`PlacementResult` with why a retry was refused (``refusal``, with status
    ``refused``); ``None`` when the retry was placed, failed again, is in progress or
    was scheduled for later."""

    refusal: RetryRefusal | None = None


def retries_left(hold: "AbstractCardHold", limit: int | None = None) -> int | None:
    """How many more times staff may retry ``hold``: ``None`` for a hold that isn't
    ``failed``, 0 for one staff kept. From its columns and ``limit`` (default
    ``CARD_HOLDS_MAX_RETRIES``); no query."""
    if hold.status != type(hold).Status.FAILED:
        return None
    if hold.kept_at is not None:
        return 0
    if limit is None:
        limit = max_retries()
    return max(limit - hold.retry_count, 0)


def _refused(refusal: RetryRefusal, **kwargs: Any) -> RetryResult:
    return RetryResult(PlacementStatus.REFUSED, refusal=refusal, **kwargs)


def _retry_not_failed(card_hold_id: int) -> RetryResult:
    """The answer for a hold that was no longer an undecided failed one when a retry
    looked: ``in_progress`` while a retry of it is being placed (another staff member's
    click won), ``refused`` otherwise."""
    CardHold = _holds()
    hold = CardHold.objects.filter(pk=card_hold_id).first()
    if (
        hold is not None
        and hold.status == CardHold.Status.SCHEDULED
        and hold.failed_at is not None
        and hold.placement_key
    ):
        return RetryResult(PlacementStatus.IN_PROGRESS, hold=hold)
    return _refused(RetryRefusal.NOT_FAILED, hold=hold)


def _claim_retry(
    card_hold_id: int, actor: "AbstractBaseUser | None"
) -> "_PlacementClaim | RetryResult":
    """Under the target's lock, then the hold's: re-check a failed hold may be retried,
    price its target now, and claim the retry in one conditional UPDATE, committed
    before Stripe is called.

    The claim counts the retry and records who asked, bumps ``placement_generation``
    and moves the failed PaymentIntent into ``previous_payment_intent_ids``, so any later
    placement has a new key and the old answer never settles it. Then:

    - a target whose window hasn't opened (:func:`deferred_hold_on`) goes back to
      ``scheduled`` for its new ``hold_on``, with no key, ``failed_at`` and
      ``failure_code`` cleared: a scheduled hold like any other, which the sweep places
      on the day (``scheduled``, answered here; Stripe isn't called);
    - otherwise it goes back to ``scheduled`` with a new key and amount, its placement
      in flight, so the sweep, the webhook and the lookup settle it as they settle any.
      Its ``failed_at`` and ``failure_code`` stay until it is authorized."""
    CardHold = _holds()
    undecided = {"status": CardHold.Status.FAILED, "kept_at__isnull": True}
    seen = _seen(card_hold_id, **undecided)
    if seen is None:
        return _retry_not_failed(card_hold_id)
    registered = _registered(seen)
    if registered is None:
        return _refused(RetryRefusal.NOT_HOLDABLE, hold=seen)
    adapter = registered[1]
    limit = max_retries()
    now = timezone.now()
    hold_on = None
    with transaction.atomic():
        target, hold = _lock_target_and_hold(seen, adapter, **undecided)
        if hold is None:
            claimed = None
        elif hold.retry_count >= limit:
            return _refused(RetryRefusal.NO_RETRIES_LEFT, target=target, hold=hold)
        elif _why_not_holdable(adapter, target) is not None:
            return _refused(RetryRefusal.NOT_HOLDABLE, target=target, hold=hold)
        elif not charged_later(adapter, target):
            return _refused(RetryRefusal.DATE_PASSED, target=target, hold=hold)
        else:
            hold_on = deferred_hold_on(adapter, target)
            claimed = _write_retry_claim(hold, adapter, target, actor, now, hold_on)
            if claimed is not None and not isinstance(claimed, RetryResult):
                send_on_commit(card_hold_retried, hold=claimed, target=target, actor=actor)
    if claimed is None:
        return _retry_not_failed(card_hold_id)
    if isinstance(claimed, RetryResult):
        return claimed
    if hold_on is not None:
        return RetryResult(PlacementStatus.SCHEDULED, target=target, hold=claimed)
    return _PlacementClaim(hold=claimed, adapter=adapter, claimed_at=now)


def _write_retry_claim(
    hold: "AbstractCardHold",
    adapter: HoldTarget,
    target: Model,
    actor: "AbstractBaseUser | None",
    now: datetime.datetime,
    hold_on: datetime.date | None,
) -> "AbstractCardHold | RetryResult | None":
    """Inside :func:`_claim_retry`'s locks: the retry's conditional UPDATE. With a
    ``hold_on`` (the window hasn't opened) the hold is scheduled for that day with no
    placement; without one, its placement is claimed now. The claimed hold, a refusal
    (nothing to hold), or ``None`` when the row changed meanwhile."""
    CardHold = type(hold)
    estimated, buffer, amount = price(adapter, target, _card_of_hold(hold))
    if amount <= 0:
        return _refused(RetryRefusal.NOT_HOLDABLE, target=target, hold=hold)
    history = list(hold.previous_payment_intent_ids or [])
    if hold.stripe_payment_intent_id:
        history.append(hold.stripe_payment_intent_id)
    retry_count = hold.retry_count
    hold.previous_payment_intent_ids = history
    hold.placement_generation += 1
    if hold_on is not None:
        # Placed later by the sweep, which then keys it from the bumped generation.
        placement: dict[str, Any] = {
            "hold_on": hold_on,
            "failed_at": None,
            "failure_code": "",
            "placement_claimed_at": None,
            **_CLEARED_PLACEMENT,
        }
    else:
        placement = {
            "placement_key": scheduled_idempotency_key(hold),
            "placement_amount_cents": amount,
            "placement_sent_at": now,
            "placement_claimed_at": now,
        }
    claimed = CardHold.objects.filter(
        pk=hold.pk,
        status=CardHold.Status.FAILED,
        kept_at__isnull=True,
        retry_count=retry_count,
    ).update(
        status=CardHold.Status.SCHEDULED,
        retry_count=F("retry_count") + 1,
        last_retried_at=now,
        last_retried_by=actor if getattr(actor, "is_authenticated", False) else None,
        previous_payment_intent_ids=history,
        stripe_payment_intent_id=None,
        placement_generation=hold.placement_generation,
        estimated_amount_cents=estimated,
        buffer_percent=buffer,
        amount_cents=amount,
        modified=now,
        **placement,
    )
    if not claimed:
        return None
    hold.refresh_from_db()
    if hold_on is not None:
        logger.info(
            "Card hold %s: retry %s of its failed placement scheduled for %s",
            hold.pk,
            hold.retry_count,
            hold_on,
        )
    else:
        logger.info("Card hold %s: retry %s of its failed placement", hold.pk, hold.retry_count)
    return hold


def retry_failed_hold(card_hold_id: int, actor: "AbstractBaseUser | None" = None) -> RetryResult:
    """Staff retry a failed off-session hold on the same saved card, as a new attempt
    with a new idempotency key (Stripe never replays the failed answer).

    Only a ``failed`` hold staff haven't kept or cancelled, with retries left
    (``CARD_HOLDS_MAX_RETRIES``, default 3; 0 keeps failed holds final), whose target is
    still holdable and dated after today. Each is re-checked under the target's lock,
    then the hold's, and the claim (:func:`_claim_retry`) commits before Stripe is
    called, so two staff retrying at once place one attempt: the other answers
    ``in_progress`` (or ``refused`` once the first was scheduled).

    A target whose window hasn't opened yet (its date moved out since the failure, with
    ``CARD_HOLDS_DEFERRAL_ENABLED`` on) isn't placed now, as its authorization would
    lapse before the date: the hold is ``scheduled`` again for its new ``hold_on``
    (``scheduled``; no Stripe call), the retry counted, and the sweep places it on the
    day like any scheduled hold. A failure then is ``failed`` again, staff are told,
    and one retry fewer is left. Otherwise it is placed now, as the sweep places a
    scheduled hold:

    - ``placed``: ``authorized``, ``failed_at`` and ``failure_code`` cleared; from here it
      is captured, released and re-armed like any authorized hold;
    - ``declined``: ``failed`` again, with the new ``failure_code``;
      ``card_hold_failed`` is sent and the adapter's ``notify_hold_failed`` tells staff;
    - ``in_progress``: no usable answer; the hold stays ``scheduled`` with its key, and
      the sweep, the webhook or the lookup settle it like any placement;
    - ``refused``: the target can't take it any more (its authorization released);
      or nothing was claimed and Stripe wasn't called (``refusal`` says why).

    ``card_hold_retried`` is sent once the claim commits. Raises
    :class:`CardHoldInTransaction` inside a transaction.
    """
    _ensure_outside_transaction()
    if not utils.stripe_configured():
        return _refused(RetryRefusal.UNAVAILABLE)
    claim = _claim_retry(card_hold_id, actor)
    if isinstance(claim, RetryResult):
        return claim
    payment_intent, error = _create_off_session(claim.hold)
    settled = _settle_placement(claim, payment_intent, error)
    return RetryResult(settled.status, target=settled.target, hold=settled.hold)

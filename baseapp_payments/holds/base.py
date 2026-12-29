"""Shared pieces of card holds: settings, results, errors and pricing."""

import datetime
import enum
import logging
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from typing import TYPE_CHECKING, Any

import stripe
from django.conf import settings
from django.db import transaction
from django.db.models import Model
from django.utils import timezone

from ..hold_targets import (
    HoldAmountMode,
    HoldTarget,
    deferral_enabled,
    window_days_of,
)
from ..models import get_card_hold_model
from ..plugin import DEFAULT_CARD_HOLD_KEY_PREFIX
from ..utils import (
    Card,
    stripe_field,
    stripe_id,
)

if TYPE_CHECKING:
    from ..models import AbstractCardHold


logger = logging.getLogger("baseapp_payments.holds")


# Stripe's codes for a capture refused because the authorization is gone.
LAPSED_AUTHORIZATION_CODES = frozenset({"charge_expired_for_capture"})


# ``cancellation_reason`` of a PaymentIntent Stripe cancelled itself when its authorization
# lapsed: ``expired`` from API version 2025-03-31.basil on, ``automatic`` before it (an
# event or object rendered at an older version still says so).
LAPSED_CANCELLATION_REASONS = frozenset({"expired", "automatic"})


# The ``cancellation_reason`` every cancel of ours sends: no money will be taken from the
# authorization. A PaymentIntent found ``canceled`` counts as cancelled by us only with it.
OUR_CANCELLATION_REASON = "abandoned"


# PaymentIntent statuses a second pass can do nothing with: the authorization is over.
TERMINAL_INTENT_STATUSES = frozenset({"canceled", "requires_payment_method"})


# A capture claim older than this belongs to a call that died; another call may take it.
CAPTURE_CLAIM_TIMEOUT = datetime.timedelta(minutes=10)


# The same for the claim of a scheduled hold's off-session placement.
PLACEMENT_CLAIM_TIMEOUT = datetime.timedelta(minutes=10)


# Stripe keeps an idempotency key for 24 hours. A charge claimed longer ago than this and
# never finished is not re-run with its key, which Stripe may have forgotten: it could
# charge a second time. It needs reconciling by hand.
CHARGE_KEY_TTL = datetime.timedelta(hours=23)


# The same for a PaymentIntent create (a placement) with no usable answer: replayed with
# its key only this long after it was first sent (``placement_sent_at``). Past it, Stripe
# may have forgotten the key, and a replay could authorize a second time, so the create
# is reconciled instead (:func:`find_hold_payment_intents`).
PLACEMENT_KEY_TTL = datetime.timedelta(hours=23)


# How far before the first send the list fallback of the lookup reads PaymentIntents.
LOOKUP_MARGIN = datetime.timedelta(hours=1)


# SetupIntent statuses a second pass can do nothing with: the card wasn't saved.
TERMINAL_SETUP_STATUSES = frozenset({"canceled", "requires_payment_method"})


SETUP_INTENT_EXPAND = ["payment_method"]


def _holds() -> type["AbstractCardHold"]:
    return get_card_hold_model()


def key_prefix() -> str:
    """The prefix of every Stripe idempotency key card holds send
    (``BASEAPP_PAYMENTS_CARD_HOLD_KEY_PREFIX``)."""
    configured = getattr(settings, "BASEAPP_PAYMENTS_CARD_HOLD_KEY_PREFIX", None)
    return configured or DEFAULT_CARD_HOLD_KEY_PREFIX


class PlacementStatus(str, enum.Enum):
    """How a placement attempt ended.

    - ``placed``: the hold is authorized and linked; ``target`` is set.
    - ``scheduled``: the target is placed and its hold will be, off-session, on
      ``hold_on`` (the card is saved; nothing is authorized yet). ``target`` is set.
    - ``card_saved``: the target's adapter doesn't use holds. The target is placed and
      its card saved; nothing is authorized, and :func:`capture` charges it on the date.
      ``target`` is set.
    - ``charge_now``: no hold is needed. The target is charged now (it has no date
      after today), so nothing was saved, authorized or linked: charge it directly,
      while the customer is present.
    - ``requires_action``: Stripe wants authentication; send ``client_secret`` to the page.
    - ``declined``: the card can't be held. Ask for another card (new attempt id).
    - ``in_progress``: this attempt is already being placed. Retry with the same attempt id.
    - ``changed``: the attempt id was reused with different parameters. Renew it and resend.
    - ``amount_changed``: the price the page showed is no longer the price.
    - ``refused``: the project's ``link`` refused (its own validation; see ``errors``), or
      the target can't take a hold (cancelled, done with the card, not holdable, or it
      already has a hold that can't be re-armed).
    """

    PLACED = "placed"
    SCHEDULED = "scheduled"
    CARD_SAVED = "card_saved"
    CHARGE_NOW = "charge_now"
    REQUIRES_ACTION = "requires_action"
    DECLINED = "declined"
    IN_PROGRESS = "in_progress"
    CHANGED = "changed"
    AMOUNT_CHANGED = "amount_changed"
    REFUSED = "refused"


@dataclass
class PlacementResult:
    status: PlacementStatus
    target: Model | None = None
    hold: "AbstractCardHold | None" = None
    client_secret: str | None = None
    intent_type: str | None = None
    errors: Any = None

    @property
    def requires_action(self) -> bool:
        return self.status == PlacementStatus.REQUIRES_ACTION

    @property
    def hold_on(self) -> datetime.date | None:
        """For a ``scheduled`` result: the day the hold will be placed."""
        if self.status != PlacementStatus.SCHEDULED or self.hold is None:
            return None
        return self.hold.hold_on


class HoldRefused(Exception):
    """Raised by a project's ``link`` to refuse placing; rolls back what ``link`` wrote
    and releases the hold. ``errors`` is passed back on the result untouched."""

    def __init__(self, errors: Any = None) -> None:
        super().__init__(errors)
        self.errors = errors


class CardHoldInTransaction(RuntimeError):
    """Placing or capturing was called inside ``transaction.atomic()``.

    The pending hold row must be committed as soon as its PaymentIntent exists, so the
    sweep can release it if the request dies; inside a transaction it would vanish with
    a rollback and leave the authorization unreleasable. A capture's claims (the capture
    and charge claims) must commit before Stripe is called, or they would hold a row
    lock across the Stripe call and vanish with a rollback. Call both from a non-atomic
    view, mutation or task (exclude it from ``ATOMIC_MUTATIONS`` / ``ATOMIC_REQUESTS``).
    """


class _AmountChanged(Exception):
    pass


class _RearmPending(Exception):
    """The target's released hold may still have a live authorization (Stripe hasn't
    confirmed its cancel): it can't be re-armed yet."""


def _ensure_outside_transaction() -> None:
    """Raise :class:`CardHoldInTransaction` when the connection isn't in autocommit mode,
    which is what any ``transaction.atomic()`` block (or ``ATOMIC_REQUESTS``) turns off.

    Uses Django's public ``transaction.get_autocommit()``. A test suite that wraps every
    test in a transaction (pytest-django's ``db``, Django's ``TestCase``) sets
    ``BASEAPP_PAYMENTS_CARD_HOLD_REQUIRE_AUTOCOMMIT = False``, and checks the guard in
    transactional tests (``transaction=True`` / ``TransactionTestCase``) with it on.
    """
    if not getattr(settings, "BASEAPP_PAYMENTS_CARD_HOLD_REQUIRE_AUTOCOMMIT", True):
        return
    if not transaction.get_autocommit():
        raise CardHoldInTransaction(
            "Card hold placement and capture must run outside transaction.atomic();"
            " see CardHoldInTransaction."
        )


def hold_amount_cents(estimated_cents: int, buffer_percent: Decimal) -> int:
    """``ceil(estimated × (1 + buffer / 100))``, in cents."""
    amount = Decimal(estimated_cents) * (Decimal(100) + Decimal(buffer_percent)) / Decimal(100)
    return int(amount.to_integral_value(rounding=ROUND_CEILING))


def price(adapter: HoldTarget, target: Model, card: Card | None) -> tuple[int, Decimal, int]:
    """``(estimated_cents, buffer_percent, amount_cents)`` of ``target`` from its adapter.

    What is held follows the adapter's ``hold_amount_mode``: ``value`` holds the estimate
    alone (any buffer the adapter returns is ignored); ``value_plus_buffer`` adds the
    buffer the adapter returned with the amount, else its ``buffer_percent()`` (which
    defaults to ``CARD_HOLDS_BUFFER_PERCENT``). An adapter that doesn't use holds holds
    nothing: ``amount_cents`` is 0.
    """
    quoted = adapter.hold_amount(target, card)
    if not adapter.uses_holds:
        return quoted.estimated_cents, Decimal(0), 0
    if HoldAmountMode(adapter.hold_amount_mode) == HoldAmountMode.VALUE:
        buffer = Decimal(0)
    elif quoted.buffer_percent is not None:
        buffer = Decimal(quoted.buffer_percent)
    else:
        buffer = Decimal(adapter.buffer_percent())
    return quoted.estimated_cents, buffer, hold_amount_cents(quoted.estimated_cents, buffer)


def charged_later(adapter: HoldTarget, target: Model) -> bool:
    """Whether ``target`` is charged after today, the only case a hold (or a saved card)
    is for. No date, today or a past date: it is charged now, directly."""
    target_date = adapter.target_date(target)
    return target_date is not None and target_date > _today()


def _today() -> datetime.date:
    """Today in the project's time zone: target dates are the project's dates."""
    return timezone.localdate()


def hold_on_for(adapter: HoldTarget, target: Model) -> datetime.date:
    """The day a scheduled hold of ``target`` is placed: its date minus the window, or
    today when it has no date."""
    target_date = adapter.target_date(target)
    if target_date is None:
        return _today()
    return target_date - datetime.timedelta(days=window_days_of(adapter))


def deferred_hold_on(adapter: HoldTarget, target: Model) -> datetime.date | None:
    """When ``target``'s hold should wait (``CARD_HOLDS_DEFERRAL_ENABLED``, and its date
    further out than the window): the day to place it. ``None``: hold it now.

    The date is asked first, so a target without one never reads Constance.
    """
    if adapter.target_date(target) is None or not deferral_enabled():
        return None
    hold_on = hold_on_for(adapter, target)
    return hold_on if hold_on > _today() else None


def _placed_status(hold: "AbstractCardHold") -> PlacementStatus:
    """What a linked hold answers its attempt: ``scheduled`` while it waits for its day
    (a ``failed`` one reads the same, as the customer sees it), ``card_saved`` for a
    saved card, ``placed`` otherwise."""
    Status = type(hold).Status
    if hold.status in (Status.SCHEDULED, Status.FAILED):
        return PlacementStatus.SCHEDULED
    if hold.status == Status.SAVED:
        return PlacementStatus.CARD_SAVED
    return PlacementStatus.PLACED


PLACED_STATUSES = (PlacementStatus.PLACED, PlacementStatus.SCHEDULED, PlacementStatus.CARD_SAVED)


class _Cancel(str, enum.Enum):
    """How a cancel in Stripe ended."""

    CANCELED = "canceled"  # cancelled now, or never existed: no authorization
    WAS_CANCELED = "was_canceled"  # cancelled before this call: no authorization either
    SUCCEEDED = "succeeded"  # it was captured: never mark it released
    REFUSED = "refused"  # anything else; logged


GONE = (_Cancel.CANCELED, _Cancel.WAS_CANCELED)


class _ForCharge(str, enum.Enum):
    RELEASED = "released"  # released by this call: nothing of ours is held, charge may follow
    CAPTURED = "captured"
    REFUSED = "refused"
    ELSEWHERE = "elsewhere"  # cancelled or released outside this call: never charge on top


class CaptureStatus(str, enum.Enum):
    """How :func:`capture` took the money.

    - ``captured``: from the hold, exactly the amount asked (now, or by an earlier call:
      never twice).
    - ``paid``: the amount is above a live hold: the hold was captured in full, then the
      difference was charged to the same card, off-session (two payments, now or by an
      earlier call: never twice). ``payment_intent`` is the difference's when this call
      charged it.
    - ``partially_paid``: as ``paid``, but the card refused the difference (``error``):
      the held amount stays taken and the rest is due (``difference_charge_failed`` was
      sent). A later call for the same amount charges the difference again, with a new
      key; :func:`mark_paid_outside` records it paid instead.
    - ``charged``: ``charge()`` ran once (its result is ``CaptureResult.charge``), for the
      full amount: the hold couldn't be captured (expired, lapsed, released to be
      rescheduled) and this call released it, or it never authorized anything (a
      ``scheduled`` hold, a ``saved`` card, a failed hold staff kept). A repeated call
      answers ``charged`` from the database, with ``charge`` ``None``, and never charges
      again.
    - ``declined``: the card declined. Declining the capture, nothing is charged, then or
      on a retry. Declining ``charge()`` (Stripe refused it for good: a ``CardError`` or a
      non-409 ``InvalidRequestError``, in ``error``), nothing was taken, and the next call
      charges again with a new key (after the customer adds another card, say).
    - ``nothing_due``: asked for 0. The hold is released and nothing is charged (also on
      a retry); the target is ``paid``, as nothing is owed. Never while the release is
      under way (``in_progress``), nor for a charge an earlier call claimed and never
      finished (``in_progress``, below).
    - ``in_progress``: another capture of this hold is running, or its placement or
      reschedule is under way. Retry later. Also asked for 0 while a charge an earlier
      call claimed never finished (it may have run): it is not re-run, and an error is
      logged for you to settle it with Stripe by hand.
    - ``not_captured``: nothing was taken by this call, and a retry won't charge either:
      decide by hand. Stripe refused to release the hold (``error``), so charging on top
      could take the money twice; the capture didn't succeed; the hold was captured
      earlier for another amount (``payment_intent``); the capture's idempotency key was
      used with other parameters; the hold was released outside this call (by
      :func:`release_for_charge`, whose caller charges, by staff, or with its target);
      the authorization was cancelled in Stripe by someone else, who may have charged;
      an earlier call declined or refused (``charge_blocked_reason``); a charge Stripe
      refused before whose target was cancelled (or deleted) since; a charge that never
      finished is older than Stripe keeps its key; or there is no such hold.
    """

    CAPTURED = "captured"
    PAID = "paid"
    PARTIALLY_PAID = "partially_paid"
    CHARGED = "charged"
    DECLINED = "declined"
    IN_PROGRESS = "in_progress"
    NOT_CAPTURED = "not_captured"
    NOTHING_DUE = "nothing_due"


@dataclass
class CaptureResult:
    status: CaptureStatus
    payment_intent: Any = None
    charge: Any = None
    error: Exception | None = None


def _captured(
    intent: Any, amount_cents: int, *, recorded_cents: int | None = None
) -> CaptureResult:
    """``captured`` when what the hold was captured for is ``amount_cents``;
    ``not_captured`` when it was another amount: this call took nothing. ``in_progress``
    when the amount isn't known yet (Stripe couldn't be read): a later call answers once
    reconciliation records it, rather than reporting an exact capture it can't vouch for."""
    received = recorded_cents
    if received is None and intent is not None:
        received = stripe_field(intent, "amount_received")
    if received is None:
        return CaptureResult(CaptureStatus.IN_PROGRESS, payment_intent=intent)
    if received and received != amount_cents:
        logger.warning(
            "PaymentIntent %s was captured for %s, not the %s asked",
            stripe_id(intent),
            received,
            amount_cents,
        )
        return CaptureResult(CaptureStatus.NOT_CAPTURED, payment_intent=intent)
    return CaptureResult(CaptureStatus.CAPTURED, payment_intent=intent)


# Stripe's answers about the request itself: a decline, a refusal of its parameters, a
# key reused with others. Anything else says nothing about the card.
_DEFINITE_STRIPE_ERRORS = (stripe.CardError, stripe.InvalidRequestError, stripe.IdempotencyError)


def _placement_failure(payment_intent: Any, error: Exception | None) -> str | None:
    """Why an off-session placement failed for good (the hold's ``failure_code``), or
    ``None``: it succeeded, or had no usable answer, which is retried with the same key.

    Only a decline, a refusal of the request (``InvalidRequestError``) or a reused key
    fails the hold. A connection error, a 5xx, a 429, a 409, a bad or revoked API key
    (``AuthenticationError``, ``PermissionError``) or any other Stripe error is no
    usable answer: the hold stays scheduled and no staff are told."""
    if error is not None:
        if getattr(error, "http_status", None) == 409 or not isinstance(
            error, _DEFINITE_STRIPE_ERRORS
        ):
            return None
        if isinstance(error, stripe.CardError):
            detail = getattr(error, "error", None)
            return (
                stripe_field(detail, "decline_code")
                or getattr(error, "code", None)
                or "card_declined"
            )
        return getattr(error, "code", None) or type(error).__name__
    status = stripe_field(payment_intent, "status")
    if status in ("requires_capture", "processing"):
        return None
    if status == "requires_action":
        return "authentication_required"
    if status == "requires_payment_method":
        declined = stripe_field(payment_intent, "last_payment_error")
        return stripe_field(declined, "decline_code") or stripe_field(declined, "code") or status
    return status or "unknown"

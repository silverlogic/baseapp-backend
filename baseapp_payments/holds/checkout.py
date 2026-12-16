"""Placing a hold while the customer is present: the first and second passes."""

import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import stripe
from django.db.models import Model, Q

from .. import utils
from ..hold_targets import (
    HoldTarget,
    target_for_model,
)
from ..utils import (
    CONFIGURATION_STRIPE_ERRORS,
    RETRYABLE_STRIPE_ERRORS,
    card_of,
    is_idempotent_replay,
    stripe_field,
    stripe_id,
)

if TYPE_CHECKING:
    from django.contrib.auth.base_user import AbstractBaseUser

    from ..models import AbstractCardHold
from .base import (
    PLACED_STATUSES,
    PLACEMENT_KEY_TTL,
    TERMINAL_INTENT_STATUSES,
    TERMINAL_SETUP_STATUSES,
    PlacementResult,
    PlacementStatus,
    _ensure_outside_transaction,
    _holds,
    _placed_status,
    _today,
    charged_later,
    deferred_hold_on,
    logger,
    price,
)
from .linking import (
    _complete,
    _may_hold,
)
from .pending import (
    _attach_send,
    _begin_send,
    _close_send,
    _send_is_stale,
    abandon_hold,
    abandon_setup,
    record_pending_hold,
    record_pending_setup,
)
from .placement import (
    place_scheduled,
)
from .stripe_api import (
    create_hold_payment_intent,
    create_hold_setup_intent,
    retrieve_payment_intent,
    retrieve_setup_intent,
    usable_payment_method,
)


def find_attempt(
    user: "AbstractBaseUser", attempt_id: uuid.UUID | str | None
) -> PlacementResult | None:
    """What this user's attempt already ended in, from its hold rows; ``None`` to go on.

    Checked first, on every pass, before any validation or Stripe call. It answers from
    the database, whatever Stripe still remembers (its idempotency keys last 24 hours),
    so an attempt id stays good for exactly one outcome:

    - a hold linked by this attempt, in any status, or a re-armed hold this attempt
      placed before (``previous_attempt_ids``): ``placed``, with that target
      (``scheduled`` while its hold waits for its day, a ``failed`` one reading the
      same, as the customer sees it; ``card_saved`` for a saved card). A target deleted
      since answers ``declined``;
    - an unlinked ``pending`` hold: ``None``; the attempt is under way (a replayed first
      pass or the second pass carries on with it);
    - any other unlinked hold (declined, refused, abandoned, swept): ``declined``; a new
      attempt id is needed;
    - no row: ``None``.
    """
    if attempt_id is None or not getattr(user, "is_authenticated", False):
        return None
    CardHold = _holds()
    rows = list(
        CardHold.objects.filter(customer=user)
        .filter(Q(attempt_id=attempt_id) | Q(previous_attempt_ids__contains=[str(attempt_id)]))
        .select_related("target_document")
    )
    linked = next((hold for hold in rows if hold.target_document_id is not None), None)
    if linked is not None:
        target = linked.target
        if target is None:
            return PlacementResult(PlacementStatus.DECLINED, hold=linked)
        return PlacementResult(_placed_status(linked), target=target, hold=linked)
    if any(hold.status == CardHold.Status.PENDING for hold in rows):
        return None
    if rows:
        return PlacementResult(PlacementStatus.DECLINED, hold=rows[0])
    return None


def find_placed(user: "AbstractBaseUser", attempt_id: uuid.UUID | str | None) -> Model | None:
    """The target this user's attempt placed (its hold authorized or scheduled, or its
    card saved), or ``None`` (see :func:`find_attempt`)."""
    found = find_attempt(user, attempt_id)
    if found is not None and found.status in PLACED_STATUSES:
        return found.target
    return None


def _create_intent(
    create: Callable[[], Any],
    *,
    user: "AbstractBaseUser",
    attempt_id: uuid.UUID | str,
    on_card_error: Callable[[stripe.CardError], None],
) -> tuple[Any, PlacementStatus | None]:
    """Create a PaymentIntent or SetupIntent: ``(intent, None)`` or ``(None, refusal)``.

    A connection error (no response), a Stripe server error (5xx) or a rate limit (429)
    may hide an intent Stripe did make, or be gone a moment later, so the create is
    retried once with the same key, which returns that intent if it exists; failing
    again answers ``in_progress``, and a retry of the attempt (same key) settles it. A
    409 (a concurrent request with the same key) is ``in_progress``; an
    ``IdempotencyError`` (same key, other parameters) is ``changed``. A card error runs
    ``on_card_error`` and declines. A bad or revoked key (``AuthenticationError``,
    ``PermissionError``) says nothing about the card: it is logged as an error and
    answers ``in_progress``, not retried; the same attempt works once the key is fixed
    (Stripe ran nothing). Any other error is a refusal Stripe caches for the key, so it
    isn't retried and declines.
    """
    for retried in (False, True):
        try:
            return create(), None
        except stripe.CardError as error:
            on_card_error(error)
            return None, PlacementStatus.DECLINED
        except CONFIGURATION_STRIPE_ERRORS:
            logger.error(
                "Stripe refused the API key creating the card hold for user %s (attempt %s)",
                user.pk,
                attempt_id,
                exc_info=True,
            )
            return None, PlacementStatus.IN_PROGRESS
        except stripe.StripeError as error:
            # Checked before the IdempotencyError type: a concurrent request with the
            # same key is a 409 raised as another StripeError subclass.
            if getattr(error, "http_status", None) == 409:
                return None, PlacementStatus.IN_PROGRESS
            if isinstance(error, stripe.IdempotencyError):
                return None, PlacementStatus.CHANGED
            if not isinstance(error, RETRYABLE_STRIPE_ERRORS):
                # An intent Stripe made anyway is unknown to us, hence an error log.
                logger.error(
                    "Stripe refused the card hold for user %s (attempt %s)",
                    user.pk,
                    attempt_id,
                    exc_info=True,
                )
                return None, PlacementStatus.DECLINED
            log = logger.error if retried else logger.warning
            log(
                "No usable answer creating the card hold for user %s (attempt %s)%s",
                user.pk,
                attempt_id,
                " on the retry" if retried else "; retrying with the same key",
                exc_info=True,
            )
    return None, PlacementStatus.IN_PROGRESS


def _authorize(
    *,
    user: "AbstractBaseUser",
    attempt_id: uuid.UUID | str,
    stripe_customer_id: str,
    payment_method: Any,
    amount_cents: int,
    currency: str,
    metadata: dict[str, str] | None,
    card_hold_id: int | None = None,
) -> tuple[Any, PlacementStatus | None]:
    """Create the PaymentIntent (see :func:`_create_intent`). A decline abandons the
    PaymentIntent Stripe sends along with it."""

    def declined(error: stripe.CardError) -> None:
        failed = stripe_id(stripe_field(getattr(error, "error", None), "payment_intent"))
        logger.info("Card hold declined for user %s (PaymentIntent %s)", user.pk, failed)
        if failed and card_hold_id is not None:
            # On the attempt's own row, which abandoning then releases.
            _attach_send(card_hold_id, failed, {"customer": user, "attempt_id": attempt_id})
        abandon_hold(
            failed,
            user=user,
            attempt_id=attempt_id,
            stripe_customer_id=stripe_customer_id,
            payment_method=payment_method,
        )

    return _create_intent(
        lambda: create_hold_payment_intent(
            user=user,
            attempt_id=attempt_id,
            stripe_customer_id=stripe_customer_id,
            payment_method=payment_method,
            amount_cents=amount_cents,
            currency=currency,
            metadata=metadata,
            card_hold_id=card_hold_id,
        ),
        user=user,
        attempt_id=attempt_id,
        on_card_error=declined,
    )


def _save_card_for_later(
    *,
    user: "AbstractBaseUser",
    attempt_id: uuid.UUID | str,
    stripe_customer_id: str,
    payment_method: Any,
    target: Model,
    link: Callable[["AbstractCardHold"], Model] | None,
    expected_amount_cents: int | None,
    currency: str,
    metadata: dict[str, str] | None,
) -> PlacementResult:
    """The first pass of a scheduled hold: save the card with an off-session SetupIntent
    (nothing is authorized), record its ``pending`` row, and link it ``scheduled``.

    Mirrors the PaymentIntent pass: same retry rules, the same replay re-read, and
    ``requires_action`` (with the SetupIntent's client secret) when the bank wants the
    customer to authenticate; :func:`complete_setup_on_session` is the second pass.
    """

    def declined(error: stripe.CardError) -> None:
        logger.info("Saving the card declined for user %s (attempt %s)", user.pk, attempt_id)

    setup_intent, refusal = _create_intent(
        lambda: create_hold_setup_intent(
            user=user,
            attempt_id=attempt_id,
            stripe_customer_id=stripe_customer_id,
            payment_method=payment_method,
            metadata=metadata,
        ),
        user=user,
        attempt_id=attempt_id,
        on_card_error=declined,
    )
    if refusal is not None:
        return PlacementResult(refusal)
    if is_idempotent_replay(setup_intent):
        try:
            setup_intent = retrieve_setup_intent(stripe_id(setup_intent))
        except stripe.StripeError:
            logger.warning(
                "Could not re-read replayed SetupIntent %s", stripe_id(setup_intent), exc_info=True
            )
            return PlacementResult(PlacementStatus.IN_PROGRESS)
    status = stripe_field(setup_intent, "status")
    if status in TERMINAL_SETUP_STATUSES:
        return PlacementResult(PlacementStatus.DECLINED)
    record_pending_setup(
        user=user,
        attempt_id=attempt_id,
        stripe_customer_id=stripe_customer_id,
        setup_intent=setup_intent,
        payment_method=payment_method,
        currency=currency,
    )
    if status == "requires_action":
        return PlacementResult(
            PlacementStatus.REQUIRES_ACTION,
            client_secret=stripe_field(setup_intent, "client_secret"),
            intent_type="setup_intent",
        )
    if status != "succeeded":
        return PlacementResult(PlacementStatus.IN_PROGRESS)
    return _place_if_due(
        _complete(
            setup_intent=setup_intent,
            link=link,
            target=target,
            expected_amount_cents=expected_amount_cents,
        )
    )


def _place_if_due(result: PlacementResult) -> PlacementResult:
    """A hold just scheduled whose day has already come (the date moved into the window
    while the card was being saved) is placed off-session at once, while deferral is on
    (:func:`place_scheduled` checks)."""
    if result.status != PlacementStatus.SCHEDULED or result.hold is None:
        return result
    if result.hold.hold_on is not None and result.hold.hold_on > _today():
        return result
    placed = place_scheduled(result.hold.pk)
    if placed is not None and placed.status == PlacementStatus.PLACED:
        placed.target = placed.target or result.target
        return placed
    # Still to be placed, or failed: the customer sees a failed hold as scheduled.
    result.hold.refresh_from_db()
    return result


def _priced_card(
    adapter: HoldTarget,
    target: Model,
    *,
    user: "AbstractBaseUser",
    attempt_id: uuid.UUID | str,
    payment_method_id: str,
    stripe_customer_id: str,
    expected_amount_cents: int | None,
) -> tuple[Any, int, PlacementResult | None]:
    """The first pass's checks before anything is created in Stripe: the card, read from
    Stripe (:func:`usable_payment_method`), and the target's price on it. Returns
    ``(payment_method, amount_cents, None)``, or ``(None, 0, answer)`` to stop: ``in_progress`` when
    Stripe gave no usable answer, ``declined`` for an unusable card or nothing to hold,
    ``amount_changed`` when the page showed another estimate."""
    try:
        payment_method = usable_payment_method(payment_method_id, stripe_customer_id)
    except stripe.StripeError:
        logger.error(
            "No usable answer reading PaymentMethod %s for user %s (attempt %s)",
            payment_method_id,
            user.pk,
            attempt_id,
            exc_info=True,
        )
        return None, 0, PlacementResult(PlacementStatus.IN_PROGRESS)
    if payment_method is None:
        return None, 0, PlacementResult(PlacementStatus.DECLINED)
    estimated, _buffer, amount = price(adapter, target, card_of(payment_method))
    if expected_amount_cents is not None and estimated != expected_amount_cents:
        return None, 0, PlacementResult(PlacementStatus.AMOUNT_CHANGED)
    if (amount if adapter.uses_holds else estimated) <= 0:
        logger.warning("Nothing to hold for user %s (attempt %s)", user.pk, attempt_id)
        return None, 0, PlacementResult(PlacementStatus.DECLINED)
    return payment_method, amount, None


def _send_on_session(
    *,
    user: "AbstractBaseUser",
    attempt_id: uuid.UUID | str,
    stripe_customer_id: str,
    payment_method: Any,
    amount_cents: int,
    currency: str,
    metadata: dict[str, str] | None,
) -> tuple[Any, PlacementStatus | None]:
    """The first pass's PaymentIntent, read live: ``(payment_intent, None)`` or
    ``(None, answer)``.

    The attempt's row is written before the create (:func:`_begin_send`). A row that
    already carries its PaymentIntent (a webhook recorded it, or an earlier pass) is
    read, not created again: Stripe could answer the create with a 5xx it saved for the
    key. A create unanswered for :data:`PLACEMENT_KEY_TTL` is never replayed: it answers
    ``in_progress`` until the sweep reconciles it and closes the attempt. A decline
    closes the row; a replayed answer is re-read, as it may describe a PaymentIntent
    cancelled since.
    """
    sending = _begin_send(
        user=user,
        attempt_id=attempt_id,
        stripe_customer_id=stripe_customer_id,
        payment_method=payment_method,
        amount_cents=amount_cents,
        currency=currency,
    )
    if sending is None:
        return None, PlacementStatus.IN_PROGRESS
    replayed_id = sending.stripe_payment_intent_id
    if replayed_id is not None and (
        sending.amount_cents != amount_cents
        or (sending.currency or "").lower() != (currency or "").lower()
        or sending.stripe_payment_method_id != stripe_id(payment_method)
    ):
        # What Stripe answers a key resent with other parameters.
        return None, PlacementStatus.CHANGED
    if replayed_id is None:
        if _send_is_stale(sending):
            logger.warning(
                "Card hold %s: its create got no usable answer for %s; reconciling, not"
                " replaying it",
                sending.pk,
                PLACEMENT_KEY_TTL,
            )
            return None, PlacementStatus.IN_PROGRESS
        payment_intent, refusal = _authorize(
            user=user,
            attempt_id=attempt_id,
            stripe_customer_id=stripe_customer_id,
            payment_method=payment_method,
            amount_cents=amount_cents,
            currency=currency,
            metadata=metadata,
            card_hold_id=sending.pk,
        )
        if refusal == PlacementStatus.DECLINED:
            _close_send(sending.pk)
        if refusal is not None or not is_idempotent_replay(payment_intent):
            return payment_intent, refusal
        replayed_id = stripe_id(payment_intent)
    try:
        return retrieve_payment_intent(replayed_id), None
    except stripe.StripeError:
        logger.warning("Could not re-read replayed PaymentIntent %s", replayed_id, exc_info=True)
        return None, PlacementStatus.IN_PROGRESS


def authorize_on_session(
    *,
    user: "AbstractBaseUser",
    attempt_id: uuid.UUID | str,
    payment_method_id: str,
    stripe_customer_id: str,
    target: Model,
    link: Callable[["AbstractCardHold"], Model] | None = None,
    expected_amount_cents: int | None = None,
    currency: str = "usd",
    metadata: dict[str, str] | None = None,
) -> PlacementResult:
    """The first pass: authorize a hold for ``target`` while the customer is present.

    A target charged now (no date after today, :func:`charged_later`) answers
    ``charge_now`` before Stripe is called: no hold is needed, and the project charges
    it directly. A target whose adapter doesn't use holds (``uses_holds = False``) has
    its card saved with an off-session SetupIntent and is linked ``saved`` (answering
    ``card_saved``): nothing is authorized, and :func:`capture` charges it on the date.

    ``target`` is priced through its adapter before Stripe is called. It may be unsaved
    (the project validates its input into an instance, and ``link`` saves it); pass a
    saved one, and no ``link``, to hold an existing target, which is then locked first;
    if its previous hold was ``released``, that row is re-armed (:func:`_rearm`), and any
    other previous hold refuses. A released hold whose cancel Stripe hasn't confirmed is
    cancelled (and confirmed) first; until Stripe confirms it, ``in_progress``.
    ``expected_amount_cents`` is the estimate the page showed: a mismatch places
    nothing. Raises :class:`CardHoldInTransaction` inside a transaction.

    With ``CARD_HOLDS_DEFERRAL_ENABLED``, a target dated further out than the window
    authorizes nothing: the card is saved with an off-session SetupIntent and the hold is
    linked ``scheduled``, answering ``scheduled`` with ``hold_on`` (or
    ``requires_action`` for the SetupIntent, whose second pass is
    :func:`complete_setup_on_session`).
    """
    _ensure_outside_transaction()
    found = find_attempt(user, attempt_id)
    if found is not None:
        return found
    if not utils.stripe_configured() or not stripe_customer_id:
        return PlacementResult(PlacementStatus.DECLINED)
    adapter = target_for_model(type(target))
    if not charged_later(adapter, target):
        return PlacementResult(PlacementStatus.CHARGE_NOW, target=target)
    refusal = _may_hold(target)
    if refusal is not None:
        # Checked again under the locks; refusing here just spares a PaymentIntent.
        return PlacementResult(refusal)

    payment_method, amount, stop = _priced_card(
        adapter,
        target,
        user=user,
        attempt_id=attempt_id,
        payment_method_id=payment_method_id,
        stripe_customer_id=stripe_customer_id,
        expected_amount_cents=expected_amount_cents,
    )
    if stop is not None:
        return stop

    if not adapter.uses_holds or deferred_hold_on(adapter, target) is not None:
        return _save_card_for_later(
            user=user,
            attempt_id=attempt_id,
            stripe_customer_id=stripe_customer_id,
            payment_method=payment_method,
            target=target,
            link=link,
            expected_amount_cents=expected_amount_cents,
            currency=currency,
            metadata=metadata,
        )

    payment_intent, refusal = _send_on_session(
        user=user,
        attempt_id=attempt_id,
        stripe_customer_id=stripe_customer_id,
        payment_method=payment_method,
        amount_cents=amount,
        currency=currency,
        metadata=metadata,
    )
    if refusal is not None:
        return PlacementResult(refusal)

    abandon = {
        "user": user,
        "attempt_id": attempt_id,
        "stripe_customer_id": stripe_customer_id,
        "payment_intent": payment_intent,
        "payment_method": payment_method,
    }
    try:
        record_pending_hold(
            user=user,
            attempt_id=attempt_id,
            stripe_customer_id=stripe_customer_id,
            payment_intent=payment_intent,
            payment_method=payment_method,
        )
    except Exception:
        # An authorization with no hold row could never be released by the sweep.
        abandon_hold(stripe_id(payment_intent), **abandon)
        raise

    status = stripe_field(payment_intent, "status")
    if status == "requires_action":
        return PlacementResult(
            PlacementStatus.REQUIRES_ACTION,
            client_secret=stripe_field(payment_intent, "client_secret"),
            intent_type="payment_intent",
        )
    if status == "requires_capture":
        return _complete(
            payment_intent=payment_intent,
            link=link,
            target=target,
            expected_amount_cents=expected_amount_cents,
        )
    abandon_hold(stripe_id(payment_intent), **abandon)
    return PlacementResult(PlacementStatus.DECLINED)


def complete_on_session(
    payment_intent_id: str,
    link: Callable[["AbstractCardHold"], Model] | None = None,
    *,
    user: "AbstractBaseUser",
    attempt_id: uuid.UUID | str,
    stripe_customer_id: str,
    target: Model | None = None,
    expected_amount_cents: int | None = None,
) -> PlacementResult:
    """The second pass, after the customer authenticated: link the PaymentIntent.

    A PaymentIntent that isn't this user's attempt is refused without being touched.
    The card is always the PaymentIntent's own. A PaymentIntent still waiting on the
    customer or on Stripe (``requires_action``, ``requires_confirmation``,
    ``processing``) answers ``in_progress`` and is left alone; only a finished one
    (``canceled``, ``requires_payment_method``) is abandoned. Under the hold's lock, a
    hold already linked returns its target; otherwise ``link`` places the target (or
    ``target``, an existing one, is used). Raises :class:`CardHoldInTransaction` inside
    a transaction.
    """
    _ensure_outside_transaction()
    found = find_attempt(user, attempt_id)
    if found is not None:
        return found
    if not utils.stripe_configured() or not stripe_customer_id:
        return PlacementResult(PlacementStatus.DECLINED)
    try:
        payment_intent = retrieve_payment_intent(payment_intent_id)
    except stripe.StripeError:
        logger.warning("Could not retrieve PaymentIntent %s", payment_intent_id, exc_info=True)
        return PlacementResult(PlacementStatus.DECLINED)

    metadata = stripe_field(payment_intent, "metadata") or {}
    if (
        stripe_id(stripe_field(payment_intent, "customer")) != stripe_customer_id
        or str(stripe_field(metadata, "user_id")) != str(user.pk)
        or str(stripe_field(metadata, "attempt_id")) != str(attempt_id)
    ):
        logger.warning(
            "PaymentIntent %s refused on the second pass: not user %s's attempt",
            payment_intent_id,
            user.pk,
        )
        return PlacementResult(PlacementStatus.DECLINED)

    status = stripe_field(payment_intent, "status")
    if status in TERMINAL_INTENT_STATUSES:
        abandon_hold(
            stripe_id(payment_intent),
            user=user,
            attempt_id=attempt_id,
            stripe_customer_id=stripe_customer_id,
            payment_intent=payment_intent,
        )
        return PlacementResult(PlacementStatus.DECLINED)
    if status != "requires_capture":
        return PlacementResult(PlacementStatus.IN_PROGRESS)
    try:
        record_pending_hold(
            user=user,
            attempt_id=attempt_id,
            stripe_customer_id=stripe_customer_id,
            payment_intent=payment_intent,
        )
    except Exception:
        # As on the first pass: an authorization with no hold row could never be released.
        abandon_hold(
            stripe_id(payment_intent),
            user=user,
            attempt_id=attempt_id,
            stripe_customer_id=stripe_customer_id,
            payment_intent=payment_intent,
        )
        raise
    return _complete(
        payment_intent=payment_intent,
        link=link,
        target=target,
        expected_amount_cents=expected_amount_cents,
    )


def complete_setup_on_session(
    setup_intent_id: str,
    link: Callable[["AbstractCardHold"], Model] | None = None,
    *,
    user: "AbstractBaseUser",
    attempt_id: uuid.UUID | str,
    stripe_customer_id: str,
    target: Model | None = None,
    expected_amount_cents: int | None = None,
) -> PlacementResult:
    """The second pass of a scheduled hold, after the customer authenticated the
    SetupIntent that saves their card: link it ``scheduled``.

    The same rules as :func:`complete_on_session`: the attempt answers first, a
    SetupIntent that isn't this user's attempt is refused untouched, one still waiting
    (``requires_action``, ``processing``) answers ``in_progress``, and a finished one that
    saved nothing (``canceled``, ``requires_payment_method``) declines. A hold whose day
    has already come is placed off-session at once. Raises :class:`CardHoldInTransaction`
    inside a transaction.
    """
    _ensure_outside_transaction()
    found = find_attempt(user, attempt_id)
    if found is not None:
        return found
    if not utils.stripe_configured() or not stripe_customer_id:
        return PlacementResult(PlacementStatus.DECLINED)
    try:
        setup_intent = retrieve_setup_intent(setup_intent_id)
    except stripe.StripeError:
        logger.warning("Could not retrieve SetupIntent %s", setup_intent_id, exc_info=True)
        return PlacementResult(PlacementStatus.DECLINED)

    metadata = stripe_field(setup_intent, "metadata") or {}
    if (
        stripe_id(stripe_field(setup_intent, "customer")) != stripe_customer_id
        or str(stripe_field(metadata, "user_id")) != str(user.pk)
        or str(stripe_field(metadata, "attempt_id")) != str(attempt_id)
    ):
        logger.warning(
            "SetupIntent %s refused on the second pass: not user %s's attempt",
            setup_intent_id,
            user.pk,
        )
        return PlacementResult(PlacementStatus.DECLINED)

    status = stripe_field(setup_intent, "status")
    if status in TERMINAL_SETUP_STATUSES:
        abandon_setup(stripe_id(setup_intent))
        return PlacementResult(PlacementStatus.DECLINED)
    if status != "succeeded":
        return PlacementResult(PlacementStatus.IN_PROGRESS)
    record_pending_setup(
        user=user,
        attempt_id=attempt_id,
        stripe_customer_id=stripe_customer_id,
        setup_intent=setup_intent,
    )
    return _place_if_due(
        _complete(
            setup_intent=setup_intent,
            link=link,
            target=target,
            expected_amount_cents=expected_amount_cents,
        )
    )

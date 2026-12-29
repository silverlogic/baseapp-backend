"""Above the hold: charging the difference, marking it paid outside, fees and invoices."""

from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING, Any

import stripe
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from .. import utils
from ..hold_targets import (
    BaseHoldTarget,
)
from ..signals import (
    difference_charge_failed,
    send_on_commit,
)
from ..utils import (
    stripe_field,
    stripe_id,
)

if TYPE_CHECKING:
    from django.contrib.auth.base_user import AbstractBaseUser

    from ..models import AbstractCardHold
from .base import (
    CAPTURE_CLAIM_TIMEOUT,
    CHARGE_KEY_TTL,
    CaptureResult,
    CaptureStatus,
    _ensure_outside_transaction,
    _holds,
    _placement_failure,
    key_prefix,
    logger,
)
from .releasing import (
    _block_charge,
)
from .state import (
    _claim_capture,
    _release_capture_claim,
    _set_payment_status,
    _store_fee,
)
from .stripe_api import (
    DIFFERENCE_KIND,
    FEE_EXPAND,
    DifferenceLookupInconclusive,
    _difference_key_of,
    _fee_of,
    difference_idempotency_key,
    find_difference_payment_intents,
)
from .targets import (
    _registered,
    _registered_adapter,
    _seen,
    _why_not_holdable,
)


def _difference_params(hold: "AbstractCardHold") -> dict[str, Any]:
    """The difference's PaymentIntent: automatic capture, off-session, on the hold's card
    and customer, naming the hold (``card_hold_id``), the kind and the key it was sent
    with, so the webhook and the lookup recognise it."""
    return {
        "amount": hold.difference_amount_cents,
        "currency": hold.currency,
        "customer": hold.stripe_customer_id,
        "payment_method": hold.stripe_payment_method_id,
        "allowed_payment_method_types": ["card"],
        "confirm": True,
        "off_session": True,
        "metadata": {
            "card_hold_id": str(hold.pk),
            "kind": DIFFERENCE_KIND,
            "difference_key": hold.difference_key,
        },
        "expand": FEE_EXPAND,
    }


def _settle_difference(
    hold: "AbstractCardHold", amount_cents: int, *, check_target: bool = False
) -> CaptureResult:
    """A hold captured in full for an amount above it, under the capture claim: answer
    from the database, or charge the difference (claimed first, in a conditional UPDATE
    committed before Stripe is called).

    Asked for another amount than the one planned: the new ask is recorded and the
    difference isn't charged (:func:`_difference_not_asked`). Paid already (the
    difference charged, or staff marked it paid outside): ``paid``. A claim whose charge
    got no usable answer is resumed with its key. After a refusal (or with
    ``check_target``, the sweep's path), the claim is taken in the same transaction that
    re-checks the target under its lock and then the hold's: a cancelled (or deleted)
    target charges nothing (``partially_paid`` after a refusal; the sweep's path blocks
    it, :func:`_difference_target_cancelled`)."""
    CardHold = type(hold)
    captured = (
        hold.captured_amount_cents if hold.captured_amount_cents is not None else hold.amount_cents
    )
    if amount_cents != captured + hold.difference_amount_cents:
        return _difference_not_asked(hold, amount_cents)
    if hold.payment_status == CardHold.PaymentStatus.PAID:
        return CaptureResult(CaptureStatus.PAID)
    if hold.requested_amount_cents != amount_cents:
        # Asked for the planned amount again after another ask: it is the last one now.
        _open_plan(hold).update(requested_amount_cents=amount_cents, modified=timezone.now())
    if hold.difference_key:
        return _charge_difference(hold.pk)
    if check_target or hold.difference_generation:
        claimed = _claim_difference_if_target_alive(hold)
        if claimed is None:
            if check_target:
                return _difference_target_cancelled(hold)
            logger.warning(
                "Card hold %s: its target was cancelled after the difference was refused;"
                " not charging it",
                hold.pk,
            )
            return CaptureResult(CaptureStatus.PARTIALLY_PAID)
    else:
        claimed = _claim_difference(hold)
    if not claimed:
        return CaptureResult(CaptureStatus.IN_PROGRESS)
    return _charge_difference(hold.pk)


def _open_plan(hold: "AbstractCardHold") -> Any:
    """The hold's row while its planned difference is neither claimed nor charged, nor
    the target paid: what a new ask may still change."""
    CardHold = type(hold)
    return CardHold.objects.filter(
        pk=hold.pk,
        status=CardHold.Status.CAPTURED,
        difference_key="",
        difference_charged_at__isnull=True,
    ).exclude(payment_status=CardHold.PaymentStatus.PAID)


def _difference_not_asked(hold: "AbstractCardHold", amount_cents: int) -> CaptureResult:
    """Under the capture claim: the hold was captured in full for a difference planned on
    top, and now ``amount_cents``, another amount, is asked for. Nothing is charged.

    The new ask is recorded (``requested_amount_cents``, a conditional UPDATE, only while
    the difference is neither claimed nor charged), so neither a retry nor the sweep
    charges the old plan. Asked for exactly the amount captured, nothing more is due: the
    plan is dropped and the target is ``paid`` (``captured``). Asked for less, the
    customer was charged more than asked: ``not_captured``, logged as an error for a
    person (refunds are out of scope); any other amount likewise."""
    CardHold = type(hold)
    captured = hold.captured_amount_cents
    if captured is not None and amount_cents == captured:
        if _set_payment_status(
            hold.pk,
            CardHold.PaymentStatus.PAID,
            (CardHold.PaymentStatus.UNPAID, CardHold.PaymentStatus.PARTIALLY_PAID),
            q=Q(
                status=CardHold.Status.CAPTURED,
                difference_key="",
                difference_charged_at__isnull=True,
                captured_amount_cents=captured,
            ),
            requested_amount_cents=amount_cents,
            difference_amount_cents=None,
        ):
            logger.warning(
                "Card hold %s: asked for the %s captured, not %s; the difference of %s is"
                " no longer due",
                hold.pk,
                captured,
                captured + hold.difference_amount_cents,
                hold.difference_amount_cents,
            )
            return CaptureResult(CaptureStatus.CAPTURED)
    else:
        _open_plan(hold).update(requested_amount_cents=amount_cents, modified=timezone.now())
    logger.error(
        "Card hold %s was captured for %s with %s due on top, not the %s asked; the"
        " difference isn't charged and it isn't marked paid. Settle it by hand.",
        hold.pk,
        captured,
        hold.difference_amount_cents,
        amount_cents,
    )
    return CaptureResult(CaptureStatus.NOT_CAPTURED)


def _claim_difference(hold: "AbstractCardHold") -> bool:
    """Claim the difference's charge with the next key (a conditional UPDATE): only a
    captured, unpaid hold with no claim, still at the generation read."""
    CardHold = type(hold)
    now = timezone.now()
    return bool(
        CardHold.objects.filter(
            pk=hold.pk,
            status=CardHold.Status.CAPTURED,
            difference_key="",
            difference_generation=hold.difference_generation,
            difference_charged_at__isnull=True,
        )
        .exclude(payment_status=CardHold.PaymentStatus.PAID)
        .update(
            difference_key=difference_idempotency_key(hold.pk, hold.difference_generation),
            difference_claimed_at=now,
            modified=now,
        )
    )


def _claim_difference_if_target_alive(hold: "AbstractCardHold") -> bool | None:
    """Claim the difference (:func:`_claim_difference`) in the transaction that re-checks
    the target, so a cancellation can't commit between the check and the claim. ``None``
    for a cancelled (or deleted) target, else whether it was claimed. The claim commits
    when this returns, before any Stripe call."""
    return _under_live_target(hold, lambda: _claim_difference(hold))


def _difference_target_alive(hold: "AbstractCardHold") -> bool:
    """Whether the hold's target is still there and not cancelled (under its lock, then
    the hold's). No Stripe call."""
    return _under_live_target(hold, lambda: True) is not None


def _under_live_target(hold: "AbstractCardHold", then: Callable[[], bool]) -> bool | None:
    """In one transaction, lock the hold's target, then the hold (that order, as
    everywhere): ``None`` when the target is gone or cancelled, else what ``then``
    returns, run under both locks. No Stripe call."""
    adapter = registered[1] if (registered := _registered(hold)) is not None else None
    if adapter is None:
        return None
    with transaction.atomic():
        target = adapter.lock(hold.target_document.object_id)
        type(hold).objects.select_for_update().filter(pk=hold.pk).first()
        if _why_not_holdable(adapter, target) == type(hold).ReleaseReason.CANCELLED:
            return None
        return then()


def _difference_target_cancelled(hold: "AbstractCardHold") -> CaptureResult:
    """The sweep found the target of a hold with its difference still due cancelled (or
    deleted): nothing is charged, and the row is marked (``charge_blocked_reason``
    ``target_cancelled``) so the sweep stops queuing it; logged once, for a person to
    decide. A ``capture()`` still charges it if the project asks."""
    CardHold = type(hold)
    if _block_charge(hold.pk, CardHold.ChargeBlock.TARGET_CANCELLED):
        logger.error(
            "Card hold %s: its target was cancelled (or deleted) with the difference of %s"
            " still due; not charging it. Decide by hand.",
            hold.pk,
            hold.difference_amount_cents,
        )
    return CaptureResult(CaptureStatus.NOT_CAPTURED)


def _charge_difference(card_hold_id: int) -> CaptureResult:
    """Charge the claimed difference (``difference_key``) off-session, once.

    Stripe's answer decides: ``succeeded`` is ``paid`` (recorded with the PaymentIntent
    and its fee); a definite refusal (a ``CardError``, a non-409 ``InvalidRequestError``,
    or a PaymentIntent left needing a payment method) is ``partially_paid``: the claim is
    dropped and the generation bumped, so the next call sends a new key. No usable answer
    (a connection error, a 5xx, a 429, a 409, a bad key, ``IdempotencyError``) propagates
    and keeps the claim: the next call replays it with the same key. A claim older than
    :data:`CHARGE_KEY_TTL` is never replayed (Stripe may have forgotten the key): it is
    reconciled from Stripe instead (:func:`_reconcile_difference`). One Stripe answered
    ``processing`` (its PaymentIntent recorded) is read back from Stripe, not replayed.
    With no claim, a refusal recorded meanwhile answers ``partially_paid``."""
    CardHold = _holds()
    hold = CardHold.objects.get(pk=card_hold_id)
    if hold.difference_charged_at is not None or hold.payment_status == CardHold.PaymentStatus.PAID:
        return CaptureResult(CaptureStatus.PAID)
    key = hold.difference_key
    if not key:
        if hold.payment_status == CardHold.PaymentStatus.PARTIALLY_PAID:
            return CaptureResult(CaptureStatus.PARTIALLY_PAID)
        return CaptureResult(CaptureStatus.NOT_CAPTURED)
    if hold.difference_payment_intent_id:
        intent = utils.get_stripe().PaymentIntent.retrieve(
            hold.difference_payment_intent_id, expand=FEE_EXPAND
        )
        return _difference_outcome(hold.pk, key, intent)
    if hold.difference_claimed_at is None or hold.difference_claimed_at < (
        timezone.now() - CHARGE_KEY_TTL
    ):
        return _reconcile_difference(hold)
    try:
        intent = utils.get_stripe().PaymentIntent.create(
            **_difference_params(hold), idempotency_key=key
        )
    except stripe.IdempotencyError:
        logger.error(
            "Card hold %s: Stripe refused the difference key %s as reused with other"
            " parameters; the first charge with it may have run. Check Stripe.",
            hold.pk,
            key,
        )
        raise
    except (stripe.CardError, stripe.InvalidRequestError) as error:
        if getattr(error, "http_status", None) == 409:
            raise
        _difference_refused(hold.pk, key, _placement_failure(None, error) or "card_declined")
        return CaptureResult(CaptureStatus.PARTIALLY_PAID, error=error)
    return _difference_outcome(hold.pk, key, intent)


def _difference_outcome(card_hold_id: int, key: str, intent: Any) -> CaptureResult:
    """Record what the difference's PaymentIntent ended in."""
    status = stripe_field(intent, "status")
    if status == "succeeded":
        _record_difference(card_hold_id, key, intent)
        return CaptureResult(CaptureStatus.PAID, payment_intent=intent)
    if status == "processing":
        # Not decided yet: the claim stays, and the webhook records the outcome. Its id is
        # kept, so the next call reads it back instead of replaying the create.
        _holds().objects.filter(
            pk=card_hold_id, difference_key=key, difference_charged_at__isnull=True
        ).update(difference_payment_intent_id=stripe_id(intent))
        return CaptureResult(CaptureStatus.IN_PROGRESS, payment_intent=intent)
    _difference_refused(card_hold_id, key, _placement_failure(intent, None) or str(status))
    return CaptureResult(CaptureStatus.PARTIALLY_PAID, payment_intent=intent)


@transaction.atomic
def _record_difference(card_hold_id: int, key: str, intent: Any) -> bool:
    """The difference claimed with ``key`` was charged: record its PaymentIntent, when,
    and its fee (when known), and the target is ``paid``. Whether this call recorded it
    (a webhook and the call itself may both try; one does).

    One transaction, so ``difference_charged_at`` never commits without ``paid``: the next
    capture answers ``paid`` from the timestamp and would never move the status."""
    CardHold = _holds()
    now = timezone.now()
    changes: dict[str, Any] = {
        "difference_payment_intent_id": stripe_id(intent),
        "difference_charged_at": now,
        "difference_failure_code": "",
        "modified": now,
    }
    fee, currency = _fee_of(intent)
    if fee is not None:
        changes["difference_fee_cents"] = fee
        if currency:
            changes["fee_currency"] = currency
    if not CardHold.objects.filter(
        pk=card_hold_id, difference_key=key, difference_charged_at__isnull=True
    ).update(**changes):
        return False
    _set_payment_status(
        card_hold_id,
        CardHold.PaymentStatus.PAID,
        (CardHold.PaymentStatus.UNPAID, CardHold.PaymentStatus.PARTIALLY_PAID),
    )
    return True


@transaction.atomic
def _difference_refused(card_hold_id: int, key: str, code: str) -> bool:
    """Stripe definitely refused the difference claimed with ``key``: nothing was taken
    for it. The claim is dropped and ``difference_generation`` bumped in one statement;
    the target is ``partially_paid`` (the hold's capture stays), and
    ``difference_charge_failed`` is sent once for this refusal. Whether this call
    recorded it.

    One transaction: a worker stopping between dropping the claim and ``partially_paid``
    would otherwise leave an ``unpaid`` row with no claim, which the sweep charges again
    with a new key though nobody asked, and the refusal notices would be lost."""
    CardHold = _holds()
    if not CardHold.objects.filter(
        pk=card_hold_id, difference_key=key, difference_charged_at__isnull=True
    ).update(
        difference_key="",
        difference_claimed_at=None,
        difference_payment_intent_id=None,
        difference_generation=F("difference_generation") + 1,
        difference_failure_code=code[:64],
        modified=timezone.now(),
    ):
        return False
    logger.warning(
        "Card hold %s: the difference charged with key %s was refused (%s)",
        card_hold_id,
        key,
        code,
    )
    _set_payment_status(
        card_hold_id, CardHold.PaymentStatus.PARTIALLY_PAID, (CardHold.PaymentStatus.UNPAID,)
    )
    hold = CardHold.objects.select_related("target_document").get(pk=card_hold_id)
    target = hold.target
    send_on_commit(
        difference_charge_failed,
        hold=hold,
        target=target,
        amount_due_cents=hold.difference_amount_cents,
        error_code=code,
    )
    adapter = _registered_adapter(target)
    if adapter is not None:
        # An adapter written against the HoldTarget Protocol before this hook existed doesn't
        # have it: fall back to the default rather than lose the notice in a log line.
        notify = getattr(adapter, "notify_partially_paid", None) or partial(
            BaseHoldTarget.notify_partially_paid, adapter
        )
        transaction.on_commit(lambda: notify(target, hold), robust=True)
    return True


def _reconcile_difference(hold: "AbstractCardHold") -> CaptureResult:
    """A difference claimed more than :data:`CHARGE_KEY_TTL` ago with no recorded answer:
    never replayed blind. Its PaymentIntents (``kind`` difference, the claim's key) are
    looked up in Stripe (:func:`find_difference_payment_intents`, never the project's
    ``BASEAPP_PAYMENTS_CARD_HOLD_LOOKUP``, written for authorizations) and the outcome
    recorded; with none found the request never ran, so the key is rotated and the
    difference charged afresh with the next one."""
    key = hold.difference_key
    try:
        found = find_difference_payment_intents(hold)
    except (stripe.StripeError, DifferenceLookupInconclusive):
        logger.warning("Could not look up card hold %s's difference", hold.pk, exc_info=True)
        return CaptureResult(CaptureStatus.IN_PROGRESS)
    statuses = [stripe_field(pi, "status") for pi in found]
    if "succeeded" in statuses:
        intent = found[statuses.index("succeeded")]
        _record_difference(hold.pk, key, intent)
        return CaptureResult(CaptureStatus.PAID, payment_intent=intent)
    if "processing" in statuses:
        return CaptureResult(CaptureStatus.IN_PROGRESS)
    if found:
        return _difference_outcome(hold.pk, key, found[0])
    logger.warning(
        "Card hold %s: nothing in Stripe answers difference %s; charging it afresh", hold.pk, key
    )
    CardHold = type(hold)
    if not CardHold.objects.filter(
        pk=hold.pk, difference_key=key, difference_charged_at__isnull=True
    ).update(
        difference_key="",
        difference_claimed_at=None,
        difference_generation=F("difference_generation") + 1,
        modified=timezone.now(),
    ):
        return CaptureResult(CaptureStatus.IN_PROGRESS)
    hold.refresh_from_db()
    if not _claim_difference(hold):
        return CaptureResult(CaptureStatus.IN_PROGRESS)
    return _charge_difference(hold.pk)


def _apply_difference(hold: "AbstractCardHold", payment_intent: Any) -> str:
    """Under the hold's lock (:func:`_apply_payment_intent`): record what Stripe says of
    a difference PaymentIntent naming this hold. Only the outstanding claim's own
    (``difference_key``) is recorded: ``recorded`` when it succeeded, ``declined`` when it
    was refused; ``current`` for the one already recorded. It is a payment, not an
    authorization, so it is never cancelled as a stray."""
    payment_intent_id = stripe_id(payment_intent)
    status = stripe_field(payment_intent, "status")
    if hold.difference_charged_at is not None:
        if hold.difference_payment_intent_id == payment_intent_id:
            return "current"
        if status == "succeeded":
            logger.error(
                "Card hold %s: difference PaymentIntent %s succeeded but %s was recorded;"
                " check Stripe",
                hold.pk,
                payment_intent_id,
                hold.difference_payment_intent_id,
            )
        return "ignored"
    key = _difference_key_of(payment_intent)
    if not key or key != hold.difference_key:
        return "ignored"
    if status == "succeeded":
        _record_difference(hold.pk, key, payment_intent)
        return "recorded"
    if status in ("requires_payment_method", "canceled"):
        _difference_refused(hold.pk, key, _placement_failure(payment_intent, None) or status)
        return "declined"
    return "ignored"


def _difference_due(hold: "AbstractCardHold") -> int | None:
    """The final amount of a captured hold whose difference is still due and was never
    refused: the amount captured plus the difference, when that is what the last
    :func:`capture` asked for (or nothing was recorded); else ``None``."""
    CardHold = type(hold)
    if (
        hold.status != CardHold.Status.CAPTURED
        or hold.difference_amount_cents is None
        or hold.difference_charged_at is not None
        or hold.payment_status != CardHold.PaymentStatus.UNPAID
        or hold.captured_amount_cents is None
        or hold.charge_blocked_reason
    ):
        return None
    amount = hold.captured_amount_cents + hold.difference_amount_cents
    if hold.requested_amount_cents is not None and hold.requested_amount_cents != amount:
        return None
    return amount


def charge_due_difference(card_hold_id: int) -> CaptureResult:
    """Re-drive the difference of a hold captured in full whose :func:`capture` never came
    back for it (the caller stopped retrying): queued by the sweep. Under the capture
    claim, through the same claimed, keyed path as :func:`capture` (a claim whose charge
    got no answer is resumed with its key, or reconciled past :data:`CHARGE_KEY_TTL`).

    Only a difference still due and never refused (``unpaid``: a refused one waits for
    the project), for the amount the last :func:`capture` asked. The target is checked
    under its lock and then the hold's, in the transaction that claims the difference: a
    cancelled (or deleted) one is not charged, and the row is marked
    (``charge_blocked_reason`` ``target_cancelled``) and logged once, for someone to
    decide; the sweep then leaves it. ``in_progress`` while a capture holds the claim,
    ``not_captured`` when nothing is due. Stripe's errors propagate. Raises
    :class:`CardHoldInTransaction` inside a transaction."""
    _ensure_outside_transaction()
    claimed_at = _claim_capture(card_hold_id)
    if claimed_at is None:
        return CaptureResult(CaptureStatus.IN_PROGRESS)
    try:
        hold = _seen(card_hold_id)
        amount_cents = _difference_due(hold) if hold is not None else None
        if amount_cents is None:
            return CaptureResult(CaptureStatus.NOT_CAPTURED)
        if hold.difference_key and not _difference_target_alive(hold):
            return _difference_target_cancelled(hold)
        return _settle_difference(hold, amount_cents, check_target=True)
    finally:
        _release_capture_claim(card_hold_id, claimed_at)


def mark_paid_outside(card_hold_id: int, actor: "AbstractBaseUser | None" = None) -> bool:
    """Staff record the rest of a ``partially_paid`` target as paid outside the app: it
    moves to ``paid`` (``paid_outside_at`` / ``paid_outside_by``), and no later
    :func:`capture` charges the difference. One conditional UPDATE, refused while a
    capture holds the claim (or a difference charge is claimed); no Stripe call. Whether
    it was marked."""
    CardHold = _holds()
    now = timezone.now()
    return _set_payment_status(
        card_hold_id,
        CardHold.PaymentStatus.PAID,
        (CardHold.PaymentStatus.PARTIALLY_PAID,),
        q=Q(difference_key="", difference_charged_at__isnull=True)
        & (
            Q(capture_claimed_at__isnull=True)
            | Q(capture_claimed_at__lt=now - CAPTURE_CLAIM_TIMEOUT)
        ),
        paid_outside_at=now,
        paid_outside_by=actor if getattr(actor, "is_authenticated", False) else None,
    )


def hold_payment_intent_ids(hold: "AbstractCardHold") -> list[str]:
    """Every PaymentIntent that took money for ``hold``'s target, oldest first: the
    hold's capture, the difference above it, or the single full charge (when the
    project's ``charge`` returned it). From the row; no query."""
    CardHold = type(hold)
    found = []
    if hold.status == CardHold.Status.CAPTURED and hold.stripe_payment_intent_id:
        found.append(hold.stripe_payment_intent_id)
    if hold.difference_charged_at is not None and hold.difference_payment_intent_id:
        found.append(hold.difference_payment_intent_id)
    if hold.charged_at is not None and hold.charge_payment_intent_id:
        found.append(hold.charge_payment_intent_id)
    return found


def attach_payments_to_invoice(card_hold_id: int, invoice_id: str) -> list[str]:
    """Record every payment of a hold's target on the project's Stripe invoice for it:
    each PaymentIntent (:func:`hold_payment_intent_ids`) not attached yet is attached
    with ``Invoice.attach_payment`` (API 2025-03-31.basil and later; a succeeded one is
    credited at once). Returns the PaymentIntent ids now on the invoice from this hold.

    The invoice must be finalized (``open``), for the hold's customer and currency, and
    its ``amount_remaining`` must cover them: create it with ``collection_method=
    "send_invoice"`` and ``auto_advance=False``, so Stripe doesn't also try to collect it.
    Each attach has its own idempotency key, and PaymentIntents already on the invoice
    (every page of ``InvoicePayment.list(invoice=...)``) are skipped, so calling it again
    is safe. Stripe's errors
    propagate. Raises :class:`CardHoldInTransaction` inside a transaction."""
    _ensure_outside_transaction()
    hold = _holds().objects.get(pk=card_hold_id)
    payment_intent_ids = hold_payment_intent_ids(hold)
    if not payment_intent_ids:
        return []
    stripe_api = utils.get_stripe()
    # Every page: the invoice's own ``payments`` holds only the first handful.
    listed = stripe_api.InvoicePayment.list(invoice=invoice_id, limit=100)
    attached = {
        stripe_id(stripe_field(stripe_field(payment, "payment"), "payment_intent"))
        for payment in listed.auto_paging_iter()
    }
    for payment_intent_id in payment_intent_ids:
        if payment_intent_id in attached:
            continue
        stripe_api.Invoice.attach_payment(
            invoice_id,
            payment_intent=payment_intent_id,
            idempotency_key=f"{key_prefix()}-invoice-{invoice_id}-{payment_intent_id}",
        )
    return payment_intent_ids


def record_fees(card_hold_id: int) -> int:
    """Read Stripe's fee for each payment of the hold whose fee isn't recorded yet (its
    balance transaction wasn't ready when it was taken), from the PaymentIntent's
    ``latest_charge.balance_transaction``. No lock held; Stripe's transient errors
    propagate. Returns how many fees it recorded (the sweep queues it again for the
    rest)."""
    hold = _holds().objects.filter(pk=card_hold_id).first()
    if hold is None:
        return 0
    due = []
    if hold.status == type(hold).Status.CAPTURED and hold.capture_fee_cents is None:
        due.append(("capture_fee_cents", hold.stripe_payment_intent_id))
    if hold.difference_charged_at is not None and hold.difference_fee_cents is None:
        due.append(("difference_fee_cents", hold.difference_payment_intent_id))
    if hold.charged_at is not None and hold.charge_fee_cents is None:
        due.append(("charge_fee_cents", hold.charge_payment_intent_id))
    recorded = 0
    for field, payment_intent_id in due:
        if not payment_intent_id:
            continue
        try:
            intent = utils.get_stripe().PaymentIntent.retrieve(payment_intent_id, expand=FEE_EXPAND)
        except stripe.InvalidRequestError:
            logger.warning("Could not read PaymentIntent %s", payment_intent_id, exc_info=True)
            continue
        recorded += _store_fee(hold.pk, field, intent)
    return recorded

"""Talking to Stripe: idempotency keys, creating and reading intents, cancelling, and
looking PaymentIntents up by metadata."""

import datetime
import uuid
from typing import TYPE_CHECKING, Any

import stripe
from django.conf import settings

from .. import utils
from ..utils import (
    PAYMENT_INTENT_EXPAND,
    RETRYABLE_STRIPE_ERRORS,
    payment_intent_status_of,
    stripe_field,
    stripe_id,
)

if TYPE_CHECKING:
    from django.contrib.auth.base_user import AbstractBaseUser

    from ..models import AbstractCardHold
from .base import (
    LOOKUP_MARGIN,
    OUR_CANCELLATION_REASON,
    SETUP_INTENT_EXPAND,
    _Cancel,
    key_prefix,
    logger,
)


def idempotency_key(user: "AbstractBaseUser", attempt_id: uuid.UUID | str) -> str:
    """The on-session key: one authorization per user and attempt."""
    return f"{key_prefix()}-hold-{user.pk}-{attempt_id}"


def usable_payment_method(payment_method_id: str, stripe_customer_id: str) -> Any | None:
    """The PaymentMethod if it's a card that is unattached or attached to this customer.

    Anything else (another customer's card, not a card, an unknown id) is ``None`` and
    logged. The card is always read from Stripe, never taken from the client.
    Stripe errors other than a refusal of the request (an unknown id) propagate: they
    say nothing about the card.
    """
    try:
        payment_method = utils.get_stripe().PaymentMethod.retrieve(payment_method_id)
    except stripe.InvalidRequestError:
        logger.warning("Could not retrieve PaymentMethod %s", payment_method_id, exc_info=True)
        return None
    owner = stripe_id(stripe_field(payment_method, "customer"))
    if stripe_field(payment_method, "type") != "card" or owner not in (None, stripe_customer_id):
        logger.warning(
            "PaymentMethod %s refused: not a card of customer %s",
            payment_method_id,
            stripe_customer_id,
        )
        return None
    return payment_method


def create_hold_payment_intent(
    *,
    user: "AbstractBaseUser",
    attempt_id: uuid.UUID | str,
    stripe_customer_id: str,
    payment_method: Any,
    amount_cents: int,
    currency: str = "usd",
    metadata: dict[str, str] | None = None,
    card_hold_id: int | None = None,
) -> Any:
    """Authorize ``amount_cents`` on the card with manual capture. Stripe errors propagate.

    A card not yet attached is authorized with ``setup_future_usage=off_session``, so
    Stripe attaches it to the customer only when the authorization succeeds.
    ``card_hold_id`` (the row written before the create) goes into the metadata, so a
    webhook or a lookup can match the PaymentIntent to it even if this answer is lost.
    """
    params: dict[str, Any] = {
        "amount": amount_cents,
        "currency": currency,
        "customer": stripe_customer_id,
        "payment_method": stripe_id(payment_method),
        # payment_method_types is a 400 since API 2026-09-30.endive; this replaces it.
        "allowed_payment_method_types": ["card"],
        "capture_method": "manual",
        "confirm": True,
        "use_stripe_sdk": True,
        "metadata": {
            **(metadata or {}),
            "user_id": str(user.pk),
            "attempt_id": str(attempt_id),
            **({"card_hold_id": str(card_hold_id)} if card_hold_id is not None else {}),
        },
        "expand": PAYMENT_INTENT_EXPAND,
        "idempotency_key": idempotency_key(user, attempt_id),
    }
    if stripe_field(payment_method, "customer") is None:
        params["setup_future_usage"] = "off_session"
    return utils.get_stripe().PaymentIntent.create(**params)


def setup_idempotency_key(user: "AbstractBaseUser", attempt_id: uuid.UUID | str) -> str:
    """The key of the SetupIntent that saves the card of a scheduled hold: one per user
    and attempt."""
    return f"{key_prefix()}-setup-{user.pk}-{attempt_id}"


def create_hold_setup_intent(
    *,
    user: "AbstractBaseUser",
    attempt_id: uuid.UUID | str,
    stripe_customer_id: str,
    payment_method: Any,
    metadata: dict[str, str] | None = None,
) -> Any:
    """Save the card for off-session use (``usage=off_session``), attaching it to the
    customer, so its hold can be placed later without them. Stripe errors propagate."""
    return utils.get_stripe().SetupIntent.create(
        customer=stripe_customer_id,
        payment_method=stripe_id(payment_method),
        allowed_payment_method_types=["card"],
        usage="off_session",
        confirm=True,
        use_stripe_sdk=True,
        metadata={
            **(metadata or {}),
            "user_id": str(user.pk),
            "attempt_id": str(attempt_id),
        },
        expand=SETUP_INTENT_EXPAND,
        idempotency_key=setup_idempotency_key(user, attempt_id),
    )


def retrieve_setup_intent(setup_intent_id: str) -> Any:
    """The SetupIntent with its PaymentMethod expanded. Stripe errors propagate."""
    return utils.get_stripe().SetupIntent.retrieve(setup_intent_id, expand=SETUP_INTENT_EXPAND)


def retrieve_payment_intent(payment_intent_id: str) -> Any:
    """The PaymentIntent with its charge and PaymentMethod expanded. Stripe errors propagate."""
    return utils.get_stripe().PaymentIntent.retrieve(
        payment_intent_id, expand=PAYMENT_INTENT_EXPAND
    )


def _cancel_payment_intent(
    payment_intent_id: str | None, card_hold_id: int
) -> tuple[_Cancel, Exception | None]:
    """Cancel a hold's PaymentIntent in Stripe. Stripe's transient errors propagate.

    Stripe's refusal names the PaymentIntent's status, so one call settles any state: a
    live authorization (``requires_capture``, even past its expiry) is cancelled, one
    missing counts as cancelled, one already ``canceled`` (by us, by Stripe when it
    lapsed, or by anyone else) is ``was_canceled``, and a ``succeeded`` one was captured.

    No idempotency key: Stripe would replay a 5xx for it for 24 hours, so every retry,
    the sweep's included, would fail that long. A retry after a lost answer finds the
    PaymentIntent ``canceled`` instead, with our reason (:func:`_release_for_charge`).
    """
    if not payment_intent_id:
        return _Cancel.CANCELED, None
    try:
        utils.get_stripe().PaymentIntent.cancel(
            payment_intent_id, cancellation_reason=OUR_CANCELLATION_REASON
        )
    except stripe.InvalidRequestError as error:
        if getattr(error, "code", None) == "resource_missing":
            return _Cancel.CANCELED, None
        status = payment_intent_status_of(error, payment_intent_id)
        if status == "canceled":
            return _Cancel.WAS_CANCELED, error
        if status == "succeeded":
            return _Cancel.SUCCEEDED, error
        logger.error(
            "Stripe refused to cancel PaymentIntent %s of card hold %s",
            payment_intent_id,
            card_hold_id,
            exc_info=True,
        )
        return _Cancel.REFUSED, error
    return _Cancel.CANCELED, None


def capture_idempotency_key(hold: "AbstractCardHold") -> str:
    """One capture per authorization: a re-armed hold gets a new key with its new
    PaymentIntent."""
    return f"{key_prefix()}-capture-{hold.stripe_payment_intent_id}"


def charge_idempotency_key(card_hold_id: int, generation: int = 0) -> str:
    """The key :func:`capture` hands the project's ``charge``: one charge per hold (a hold
    charged instead is never re-armed) and ``generation`` (``charge_generation``). A
    charge Stripe definitely refused bumps the generation, so the next one gets a new key
    instead of Stripe replaying that refusal for 24 hours."""
    return f"{key_prefix()}-charge-{card_hold_id}-{generation}"


# Every payment's balance transaction, for Stripe's actual fee.
FEE_EXPAND = ["latest_charge.balance_transaction"]


# ``metadata['kind']`` of the difference PaymentIntent this module creates above a hold:
# reconciliation records it as the difference, never as a stray authorization.
DIFFERENCE_KIND = "difference"


def difference_idempotency_key(card_hold_id: int, generation: int = 0) -> str:
    """The key of the charge of the difference above a captured hold: one per hold and
    ``generation`` (``difference_generation``), bumped by each charge Stripe definitely
    refused, so a retry after a decline isn't Stripe replaying that decline."""
    return f"{key_prefix()}-difference-{card_hold_id}-{generation}"


def _fee_of(payment_intent: Any) -> tuple[int | None, str]:
    """Stripe's fee for a PaymentIntent's charge and its currency, from the expanded
    ``latest_charge.balance_transaction``; ``(None, "")`` when it isn't there (not
    expanded, or Stripe hasn't made the balance transaction yet)."""
    transaction_ = stripe_field(
        stripe_field(payment_intent, "latest_charge"), "balance_transaction"
    )
    fee = stripe_field(transaction_, "fee")
    if fee is None:
        return None, ""
    return int(fee), str(stripe_field(transaction_, "currency") or "")


def _is_difference(payment_intent: Any) -> bool:
    return stripe_field(stripe_field(payment_intent, "metadata"), "kind") == DIFFERENCE_KIND


def _difference_key_of(payment_intent: Any) -> str:
    return str(stripe_field(stripe_field(payment_intent, "metadata"), "difference_key") or "")


def scheduled_idempotency_key(hold: "AbstractCardHold") -> str:
    """The key of one scheduled placement of ``hold``: stable across retries of it, new
    for each attempt (re-arming gives a new one), each authorization the row held
    before (rescheduling a placed hold moves it to ``previous_payment_intent_ids``) and
    each placement reconciled with nothing found in Stripe (``placement_generation``)."""
    generation = len(hold.previous_payment_intent_ids or [])
    key = f"{key_prefix()}-hold-scheduled-{hold.pk}-{hold.attempt_id}-{generation}"
    return f"{key}-{hold.placement_generation}" if hold.placement_generation else key


#
# A create with no usable answer (a 5xx, a connection error) may hide an authorization
# Stripe made. Replaying its key settles it, but only while Stripe keeps the key (24 hours
# at least). Past that a replay runs as a fresh request. So authorizations are matched to
# their row by ``metadata['card_hold_id']`` instead: from Stripe's webhooks (primary,
# :func:`reconcile_payment_intent`), and by a lookup once the key is
# :data:`PLACEMENT_KEY_TTL` old (:func:`_reconcile_placement`, :func:`reconcile_stale_send`).

# Statuses of a PaymentIntent that may still authorize, or holds, money: cancelled when
# they turn up on a hold that doesn't carry them.
_CANCELLABLE_STATUSES = frozenset({"requires_capture", "requires_action", "requires_confirmation"})


LOOKUP_EXPAND = ["data.latest_charge", "data.payment_method"]


def find_hold_payment_intents(hold: "AbstractCardHold") -> list[Any]:
    """Every PaymentIntent in Stripe whose metadata names ``hold`` (``card_hold_id``).

    Stripe's Search first (``metadata['card_hold_id']:'<id>'``). Search can lag about a
    minute behind and isn't offered in every region (India, say): when it refuses, the
    customer's PaymentIntents created since the first send (less :data:`LOOKUP_MARGIN`)
    are listed and filtered by the metadata. Stripe's transient errors propagate. Swap it
    with ``BASEAPP_PAYMENTS_CARD_HOLD_LOOKUP`` (a dotted path to a function of the hold).
    """
    return _search_metadata(
        hold, "card_hold_id", str(hold.pk), hold.placement_sent_at or hold.created
    )


class DifferenceLookupInconclusive(Exception):
    """Stripe's Search found no difference PaymentIntent and there was no customer to list
    them for, so its absence couldn't be confirmed."""


def find_difference_payment_intents(hold: "AbstractCardHold") -> list[Any]:
    """The difference PaymentIntents in Stripe sent with ``hold``'s outstanding
    ``difference_key``: Search on ``metadata['difference_key']``, else the customer's
    PaymentIntents since the claim, as :func:`find_hold_payment_intents` does. Always this
    module's own lookup, never ``BASEAPP_PAYMENTS_CARD_HOLD_LOOKUP``: a project's lookup
    written for authorizations could miss a succeeded payment, and the difference would
    then be charged twice."""
    since = hold.difference_claimed_at or hold.created
    found = _search_metadata(hold, "difference_key", hold.difference_key, since)
    if not found:
        # Search can miss recent writes, and an empty answer here lets the caller charge
        # again with a new key: absence is confirmed by listing the customer's
        # PaymentIntents, which reads current data. With no customer to list, it can't be.
        if not hold.stripe_customer_id:
            raise DifferenceLookupInconclusive(hold.pk)
        found = _list_metadata(hold, "difference_key", hold.difference_key, since)
    return [
        payment_intent
        for payment_intent in found
        if _is_difference(payment_intent) and _metadata_hold_id(payment_intent) == str(hold.pk)
    ]


def _search_metadata(
    hold: "AbstractCardHold", field: str, value: str, since: datetime.datetime
) -> list[Any]:
    """The PaymentIntents whose ``metadata[field]`` is ``value``: Stripe's Search, or,
    when Search refuses (anything but a transient error), the hold's customer's
    PaymentIntents created since ``since`` (less :data:`LOOKUP_MARGIN`), filtered."""
    stripe_api = utils.get_stripe()
    try:
        found = stripe_api.PaymentIntent.search(
            query=f"metadata['{field}']:'{value}'", expand=LOOKUP_EXPAND, limit=100
        )
        return list(found.auto_paging_iter())
    except RETRYABLE_STRIPE_ERRORS:
        raise
    except stripe.StripeError:
        logger.warning(
            "PaymentIntent search refused for card hold %s; listing instead", hold.pk, exc_info=True
        )
    if not hold.stripe_customer_id:
        return []
    return _list_metadata(hold, field, value, since)


def _list_metadata(
    hold: "AbstractCardHold", field: str, value: str, since: datetime.datetime
) -> list[Any]:
    """The hold's customer's PaymentIntents created since ``since`` (less
    :data:`LOOKUP_MARGIN`) whose ``metadata[field]`` is ``value``."""
    listed = utils.get_stripe().PaymentIntent.list(
        customer=hold.stripe_customer_id,
        created={"gte": int((since - LOOKUP_MARGIN).timestamp())},
        expand=LOOKUP_EXPAND,
        limit=100,
    )
    return [
        payment_intent
        for payment_intent in listed.auto_paging_iter()
        if str(stripe_field(stripe_field(payment_intent, "metadata"), field) or "") == value
    ]


def _lookup(hold: "AbstractCardHold") -> list[Any]:
    """The project's lookup (``BASEAPP_PAYMENTS_CARD_HOLD_LOOKUP``), else
    :func:`find_hold_payment_intents`; only the PaymentIntents naming ``hold``, the ones
    that may hold money first, then oldest first. An override must return every
    PaymentIntent carrying the hold's ``card_hold_id``, in any status and of any kind. The
    difference is never looked up through it (:func:`find_difference_payment_intents`)."""
    from django.utils.module_loading import import_string

    configured = getattr(settings, "BASEAPP_PAYMENTS_CARD_HOLD_LOOKUP", None)
    lookup = import_string(configured) if configured else find_hold_payment_intents
    found = [pi for pi in lookup(hold) if _metadata_hold_id(pi) == str(hold.pk)]
    return sorted(
        found,
        key=lambda pi: (
            stripe_field(pi, "status") != "requires_capture",
            stripe_field(pi, "created") or 0,
        ),
    )


def _metadata_hold_id(payment_intent: Any) -> str:
    return str(stripe_field(stripe_field(payment_intent, "metadata"), "card_hold_id") or "")

"""Placing, releasing and capturing card holds.

The flow a project's create mutation drives, while the customer is present:

1. :func:`authorize_on_session` (first pass): returns what an attempt already ended in,
   else reads the card from Stripe, prices the target, authorizes a manual-capture
   PaymentIntent and records a ``pending`` hold. When Stripe needs authentication
   (3D Secure) it returns ``requires_action`` and a client secret.
2. :func:`complete_on_session` (second pass, after authentication): checks the
   PaymentIntent is this user's attempt, then links it.

Linking happens under the hold's row lock with no Stripe call inside: the project's
``link`` callable creates (or the caller names) the target, the target is re-checked and
re-priced through its adapter, and the hold is linked and ``authorized``. Any refusal
releases the still-unlinked hold; a linked hold is never cancelled by placing.

Both passes must run outside any transaction (:class:`CardHoldInTransaction`): the
pending hold row has to be committed the moment the PaymentIntent exists.

Only a target charged in the future takes a hold: one dated today, in the past or not at
all answers ``charge_now`` before anything else, and the project charges it directly.
A target whose adapter doesn't use holds (``uses_holds = False``) authorizes nothing:
its card is saved with a SetupIntent (a ``saved`` row) and :func:`capture` charges it
on the date, once.

A target dated further out than the window (``CARD_HOLDS_DEFERRAL_ENABLED``) gets a
``scheduled`` hold instead: the first pass saves the card with an off-session SetupIntent
(:func:`complete_setup_on_session` is its second pass) and authorizes nothing. The sweep
places it on its ``hold_on`` day (:func:`place_scheduled`), off-session; a refusal is
final (``failed``) and staff decide it (:func:`retry_failed_hold`, up to
``CARD_HOLDS_MAX_RETRIES`` times; :func:`keep_failed_hold`; :func:`cancel_failed_hold`). :func:`reschedule` follows a change of the target's date.

Lock order, everywhere: the target's adapter ``lock()`` first, then the hold. Stripe is
never called while a row lock is held. See "Card holds" in the package README.
"""

# ruff: noqa: F401 -- private names are re-exported for tests and the task module.
# The package re-exports what the former holds.py module defined, so ``baseapp_payments.holds.<name>`` keeps
# working for projects and the task module. Patch a name where it is looked up (each
# module that imports it), not here: see ``baseapp_payments.tests.helpers.patch_holds``.
from .base import (
    CAPTURE_CLAIM_TIMEOUT,
    CHARGE_KEY_TTL,
    PLACEMENT_CLAIM_TIMEOUT,
    PLACEMENT_KEY_TTL,
    CaptureResult,
    CaptureStatus,
    CardHoldInTransaction,
    HoldRefused,
    PlacementResult,
    PlacementStatus,
    _Cancel,
    _captured,
    _placement_failure,
    charged_later,
    deferred_hold_on,
    hold_amount_cents,
    hold_on_for,
    key_prefix,
    price,
)
from .capturing import (
    capture,
)
from .checkout import (
    _place_if_due,
    authorize_on_session,
    complete_on_session,
    complete_setup_on_session,
    find_attempt,
    find_placed,
)
from .difference import (
    _apply_difference,
    _charge_difference,
    _claim_difference,
    _difference_refused,
    _difference_target_cancelled,
    _record_difference,
    _settle_difference,
    attach_payments_to_invoice,
    charge_due_difference,
    hold_payment_intent_ids,
    mark_paid_outside,
    record_fees,
)
from .linking import (
    _complete,
    _may_hold,
    _rearmable,
)
from .payments import (
    _charge_again,
    _charge_instead,
    _charge_released,
    _nothing_due,
)
from .pending import (
    _close_send,
    abandon_hold,
    abandon_setup,
    record_pending_hold,
    record_pending_setup,
    release_on_commit,
)
from .placement import (
    place_scheduled,
)
from .reconcile import (
    reconcile_payment_intent,
    reconcile_stale_send,
)
from .releasing import (
    capturable_hold,
    release,
    release_for_charge,
)
from .rescheduling import (
    reschedule,
    reschedule_hold,
    reschedule_on_commit,
)
from .settlement import (
    _create_off_session,
)
from .staff import (
    RetryRefusal,
    _write_retry_claim,
    cancel_failed_hold,
    keep_failed_hold,
    retries_left,
    retry_failed_hold,
)
from .state import (
    _forget_stray,
    _record_capture_from_stripe,
    _store_fee,
    claim_orphan,
    clear_release_in_flight,
    mark_captured,
    mark_release_in_flight,
    mark_released,
    record_captured_amount,
)
from .stripe_api import (
    DIFFERENCE_KIND,
    DifferenceLookupInconclusive,
    _cancel_payment_intent,
    capture_idempotency_key,
    charge_idempotency_key,
    create_hold_payment_intent,
    difference_idempotency_key,
    find_difference_payment_intents,
    find_hold_payment_intents,
    idempotency_key,
    retrieve_payment_intent,
    scheduled_idempotency_key,
    setup_idempotency_key,
    usable_payment_method,
)
from .targets import (
    _lock_target_and_hold,
    _registered_adapter,
    _why_not_holdable,
    card_in_use,
    in_use_payment_method_ids,
    open_hold_ids_for,
    payment_method_in_use,
    release_target_holds_on_commit,
)

__all__ = [
    "CHARGE_KEY_TTL",
    "DIFFERENCE_KIND",
    "attach_payments_to_invoice",
    "difference_idempotency_key",
    "hold_payment_intent_ids",
    "mark_paid_outside",
    "record_fees",
    "CaptureResult",
    "CaptureStatus",
    "CardHoldInTransaction",
    "HoldRefused",
    "PlacementResult",
    "PlacementStatus",
    "abandon_hold",
    "abandon_setup",
    "authorize_on_session",
    "cancel_failed_hold",
    "capturable_hold",
    "capture",
    "capture_idempotency_key",
    "charge_idempotency_key",
    "charged_later",
    "card_in_use",
    "payment_method_in_use",
    "clear_release_in_flight",
    "claim_orphan",
    "complete_on_session",
    "complete_setup_on_session",
    "deferred_hold_on",
    "find_attempt",
    "find_hold_payment_intents",
    "find_placed",
    "hold_amount_cents",
    "hold_on_for",
    "in_use_payment_method_ids",
    "keep_failed_hold",
    "mark_captured",
    "mark_release_in_flight",
    "mark_released",
    "open_hold_ids_for",
    "place_scheduled",
    "PLACEMENT_KEY_TTL",
    "reconcile_payment_intent",
    "reconcile_stale_send",
    "record_pending_hold",
    "record_pending_setup",
    "release",
    "release_for_charge",
    "release_on_commit",
    "release_target_holds_on_commit",
    "reschedule",
    "reschedule_hold",
    "reschedule_on_commit",
    "scheduled_idempotency_key",
    "setup_idempotency_key",
    "usable_payment_method",
]

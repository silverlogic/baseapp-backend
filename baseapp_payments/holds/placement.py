"""Placing a scheduled hold once its day has come (the sweep's job)."""

from typing import TYPE_CHECKING

from .. import utils

if TYPE_CHECKING:
    pass
from .base import (
    PlacementResult,
    _ensure_outside_transaction,
)
from .pending import (
    _send_is_stale,
)
from .reconcile import (
    _reconcile_placement,
)
from .settlement import (
    _claim_placement,
    _create_off_session,
    _PlacementClaim,
    _settle_placement,
)


def place_scheduled(card_hold_id: int) -> PlacementResult | None:
    """Place a scheduled hold off-session, once its day has come (the sweep's job).

    The hold is claimed first, under the target's lock and then its own, and the claim
    commits before Stripe is called, so overlapping sweeps or a redelivered task place
    it once: a concurrent call answers ``in_progress`` and calls nothing. Stripe gets
    one off-session, manual-capture PaymentIntent for the target's current hold amount
    (estimate plus buffer), with :func:`scheduled_idempotency_key`.

    - ``placed``: authorized, with the expiry read from ``capture_before``;
    - ``declined``: refused for good (a decline, ``authentication_required``, any
      non-retryable Stripe error). The hold is ``failed`` with its ``failure_code``,
      ``card_hold_failed`` is sent and the adapter's ``notify_hold_failed`` tells staff.
      Never retried on its own (staff may: :func:`retry_failed_hold`), and the
      customer isn't told;
    - ``in_progress``: no usable answer (a connection error, 5xx, 429, 409); the hold
      stays scheduled with its key, and the next sweep retries it, so Stripe replays any
      authorization it made. Only for :data:`PLACEMENT_KEY_TTL` after the key was first
      sent: past it, the placement is reconciled (:func:`_reconcile_placement`) instead;
    - ``refused``: the target can't take its hold (released, with no Stripe call, when
      it is cancelled or done with the card); ``scheduled``: its day hasn't come.

    ``None`` when there is nothing to place. Raises :class:`CardHoldInTransaction`
    inside a transaction.
    """
    _ensure_outside_transaction()
    if not utils.stripe_configured():
        return None
    claim = _claim_placement(card_hold_id)
    if not isinstance(claim, _PlacementClaim):
        return claim
    if _send_is_stale(claim.hold):
        return _reconcile_placement(claim)
    payment_intent, error = _create_off_session(claim.hold)
    return _settle_placement(claim, payment_intent, error)

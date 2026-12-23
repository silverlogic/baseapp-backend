"""
djmail backends that also write the email log.

Use one of them as ``EMAIL_BACKEND`` in place of djmail's; ``DJMAIL_REAL_BACKEND`` still
names the transport. Every email gets a djmail ``Message`` and a log row, written together
before anything is sent, so the row exists (and an idempotency key is taken) even when the
transport fails.
"""

from typing import Any, Sequence

from django.core.mail import EmailMessage
from django.db import transaction
from django.db.models import Q
from djmail.backends import base as djmail_base
from djmail.backends import default as djmail_default
from djmail.models import Message

from .services import (
    close_connection,
    create_message_log,
    deliver_message,
    fail_messages,
    for_each_claimed,
    get_transport,
    hold_low_priority,
    is_low_priority,
    open_connection,
)

# Fields delivering a message sets, copied back to the caller's instances.
_OUTCOME_FIELDS = ("status", "retry_count", "exception", "sent_at")


class EmailLogBackendMixin:
    def __init__(self, *args: Any, transport: Any = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # The connection delivering the messages; None is services.get_transport().
        self.transport = transport


class EmailBackend(EmailLogBackendMixin, djmail_default.EmailBackend):
    """djmail's synchronous backend, plus the log row and visible transport errors."""

    def send_messages(self, email_messages: Sequence[EmailMessage]) -> int:
        if not email_messages:
            return 0

        # Store everything first, as djmail does; a repeated idempotency key yields None.
        stored = [(email, create_message_log(email)) for email in email_messages]
        stored = [(email, message) for email, message in stored if message is not None]
        if not stored:
            return 0

        sent = 0
        to_deliver = []
        for email, message in stored:
            if is_low_priority(email):
                hold_low_priority(message, email.priority)
                sent += 1
            else:
                to_deliver.append(message)
        if not to_deliver:
            return sent

        uuids = [message.uuid for message in to_deliver]
        # Each message is claimed like the worker and the retry task claim theirs: if the
        # retry task takes a message of a long batch for a lost draft, only one sends it.
        still_draft = Q(status=Message.STATUS_DRAFT)
        connection = self.transport or get_transport()
        # An unreachable transport fails every message, readably, rather than raising.
        error = open_connection(connection)
        if error:
            fail_messages(uuids, still_draft, error)
        else:
            try:
                for_each_claimed(
                    uuids, still_draft, lambda message: deliver_message(message, connection)
                )
            finally:
                close_connection(connection)
        return sent + _refresh_outcomes(to_deliver)


def _refresh_outcomes(messages: list[Message]) -> int:
    """
    Copy each message's delivery outcome to the caller's instance (the log rows hold
    them), and return how many are sent, by this call or by a retry that claimed one.
    """
    outcomes = {
        row["uuid"]: row
        for row in Message.objects.filter(uuid__in=[m.uuid for m in messages]).values(
            "uuid", *_OUTCOME_FIELDS
        )
    }
    for message in messages:
        for field in _OUTCOME_FIELDS:
            if message.uuid in outcomes:
                setattr(message, field, outcomes[message.uuid][field])
    return sum(message.status == Message.STATUS_SENT for message in messages)


# Built on djmail's base backend rather than djmail.backends.celery: importing that module
# imports djmail.tasks, which creates a Celery app named "djmail" and makes it the current app
# of the importing thread. send_messages is replaced entirely, so nothing of it is needed.
class CeleryEmailBackend(EmailLogBackendMixin, djmail_base.BaseEmailBackend):
    """
    djmail's Celery backend, plus the log row.

    Unlike djmail's, the message and its row are written in the calling process, so the row
    is there (status ``queued``) as soon as ``send()`` returns; the worker only delivers,
    once the surrounding transaction commits. Returns the number of messages queued. When
    the task cannot be queued (the broker is down), the messages are marked failed for the
    retry task instead of raising after the caller's commit.
    """

    def send_messages(self, email_messages: Sequence[EmailMessage]) -> int:
        if not email_messages:
            return 0

        from .tasks import enqueue_messages

        queued = 0
        uuids = []
        for email in email_messages:
            message = create_message_log(email)
            if message is None:
                continue
            queued += 1
            if is_low_priority(email):
                hold_low_priority(message, email.priority)
            else:
                uuids.append(message.uuid)

        if uuids:
            transaction.on_commit(lambda: enqueue_messages(uuids))
        return queued

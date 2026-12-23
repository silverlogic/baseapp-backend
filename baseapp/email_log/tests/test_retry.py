"""
What ``retry_failed_emails`` sends, through which transport, and what it leaves alone: a
message it cannot read, the transport when only ``EMAIL_BACKEND`` names one, and messages
too old to send.
"""

from datetime import timedelta

import pytest
from django.core import mail
from django.utils import timezone
from djmail.models import Message

from baseapp.email_log.backends import CeleryEmailBackend
from baseapp.email_log.models import get_email_log_model
from baseapp.email_log.services import get_email_log, send_logged
from baseapp.email_log.tasks import retry_failed_emails, retry_max_age

from .conftest import LOCMEM_BACKEND
from .helpers import make_email

EmailLog = get_email_log_model()

pytestmark = pytest.mark.django_db

FAILING_BACKEND = "baseapp.email_log.tests.helpers.FailingBackend"


def _failed(subject: str = "Your invoice", *, days_ago: float = 0) -> "EmailLog":
    """A logged email whose delivery failed, written ``days_ago``."""
    log = send_logged(make_email(subject=subject), idempotency_key=None)
    log.refresh_from_db()
    assert log.status == "failed"
    if days_ago:
        Message.objects.filter(uuid=log.message_id).update(
            created_at=timezone.now() - timedelta(days=days_ago)
        )
    return log


def _status(log: "EmailLog") -> str:
    log.refresh_from_db()
    return log.status


# A message that cannot be read


def test_an_unreadable_message_does_not_stop_the_others(failing_transport, settings) -> None:
    unlogged = Message.objects.create(
        subject="Imported without a pickle", status=Message.STATUS_FAILED, retry_count=0
    )
    good = _failed("Good")
    settings.DJMAIL_REAL_BACKEND = LOCMEM_BACKEND
    settings.DJMAIL_MAX_RETRY_NUMBER = 1

    assert retry_failed_emails() == 1
    assert _status(good) == "sent"
    assert [email.subject for email in mail.outbox] == ["Good"]
    unlogged.refresh_from_db()
    assert unlogged.status == Message.STATUS_FAILED
    assert unlogged.retry_count == 1
    assert "EOFError" in unlogged.exception

    # It counts attempts like any failure, and is discarded once out of retries.
    retry_failed_emails()
    retry_failed_emails()
    unlogged.refresh_from_db()
    assert unlogged.status == Message.STATUS_DISCARDED


def test_a_logged_message_without_a_pickle_is_rebuilt_from_its_row(
    failing_transport, settings
) -> None:
    log = send_logged(make_email(subject="Imported", cc=["cc@example.com"]), idempotency_key=None)
    Message.objects.filter(uuid=log.message_id).update(data="")
    settings.DJMAIL_REAL_BACKEND = LOCMEM_BACKEND

    assert retry_failed_emails() == 1

    assert _status(log) == "sent"
    (sent,) = mail.outbox
    assert sent.subject == "Imported"
    assert sent.cc == ["cc@example.com"]
    # The rebuilt email is stored, so djmail can read it from now on.
    assert Message.objects.get(uuid=log.message_id).get_email_message().subject == "Imported"


def test_a_message_that_cannot_be_rebuilt_fails(failing_transport, settings) -> None:
    email = make_email()
    email.attach("invoice.pdf", b"%PDF", "application/pdf")
    log = send_logged(email, idempotency_key=None)
    Message.objects.filter(uuid=log.message_id).update(data="")
    settings.DJMAIL_REAL_BACKEND = LOCMEM_BACKEND

    assert retry_failed_emails() == 0

    log.refresh_from_db()
    assert log.status == "failed"
    assert "invoice.pdf" in log.error
    assert mail.outbox == []


# The transport


def test_retry_delivers_through_a_plain_email_backend(settings) -> None:
    """With a plain EMAIL_BACKEND and no DJMAIL_REAL_BACKEND, retries use EMAIL_BACKEND."""
    del settings.DJMAIL_REAL_BACKEND
    settings.EMAIL_BACKEND = FAILING_BACKEND
    log = send_logged(make_email(), idempotency_key=None)
    assert _status(log) == "failed"

    settings.EMAIL_BACKEND = LOCMEM_BACKEND
    assert retry_failed_emails() == 1
    assert _status(log) == "sent"
    assert len(mail.outbox) == 1


def test_low_priority_email_is_held_and_sent_through_a_plain_email_backend(settings) -> None:
    del settings.DJMAIL_REAL_BACKEND
    settings.EMAIL_BACKEND = LOCMEM_BACKEND
    email = make_email()
    email.priority = Message.PRIORITY_LOW
    log = send_logged(email, idempotency_key=None)
    assert mail.outbox == []

    assert retry_failed_emails() == 1
    assert _status(log) == "sent"
    assert len(mail.outbox) == 1


def test_real_backend_wins_over_a_plain_email_backend(settings) -> None:
    settings.EMAIL_BACKEND = FAILING_BACKEND
    settings.DJMAIL_REAL_BACKEND = FAILING_BACKEND
    log = send_logged(make_email(), idempotency_key=None)

    settings.DJMAIL_REAL_BACKEND = LOCMEM_BACKEND
    assert retry_failed_emails() == 1
    assert _status(log) == "sent"


# Maximum age


def test_default_max_age_is_seven_days(settings) -> None:
    assert retry_max_age() == timedelta(days=7)
    settings.BASEAPP_EMAIL_LOG_RETRY_MAX_AGE_DAYS = -1
    assert retry_max_age() is None


@pytest.mark.parametrize("value", [0, -2, None, "7", True, 1.5])
def test_invalid_max_age_falls_back_to_the_default(settings, value, caplog) -> None:
    settings.BASEAPP_EMAIL_LOG_RETRY_MAX_AGE_DAYS = value
    assert retry_max_age() == timedelta(days=7)
    assert "BASEAPP_EMAIL_LOG_RETRY_MAX_AGE_DAYS" in caplog.text


def test_messages_within_the_max_age_are_sent_older_ones_discarded(
    failing_transport, settings
) -> None:
    inside = _failed("Inside", days_ago=6.9)
    past = _failed("Past", days_ago=7.1)
    held = make_email(subject="Held long ago")
    held.priority = Message.PRIORITY_LOW
    held_log = send_logged(held, idempotency_key=None)
    Message.objects.filter(uuid=held_log.message_id).update(
        created_at=timezone.now() - timedelta(days=30)
    )
    settings.DJMAIL_REAL_BACKEND = LOCMEM_BACKEND

    assert retry_failed_emails() == 1

    assert _status(inside) == "sent"
    assert _status(past) == "discarded"
    assert _status(held_log) == "discarded"
    assert [email.subject for email in mail.outbox] == ["Inside"]
    # A discarded email can still be resent by hand.
    from baseapp.email_log.services import resend

    assert resend(past).status == "sent"


def test_max_age_applies_to_unlogged_messages(settings) -> None:
    from djmail.backends.default import EmailBackend as DjmailBackend

    DjmailBackend().send_messages([make_email(subject="Old"), make_email(subject="Recent")])
    Message.objects.update(status=Message.STATUS_FAILED, retry_count=0)
    Message.objects.filter(subject="Old").update(created_at=timezone.now() - timedelta(days=900))
    mail.outbox.clear()

    assert retry_failed_emails() == 1

    assert Message.objects.get(subject="Old").status == Message.STATUS_DISCARDED
    assert [email.subject for email in mail.outbox] == ["Recent"]


def test_max_age_applies_to_lost_drafts(django_capture_on_commit_callbacks) -> None:
    email = make_email()
    with django_capture_on_commit_callbacks(execute=False):
        CeleryEmailBackend().send_messages([email])
    log = get_email_log(email)
    Message.objects.filter(uuid=log.message_id).update(
        created_at=timezone.now() - timedelta(days=8)
    )
    unlogged = Message.objects.create(subject="Plain djmail draft", status=Message.STATUS_DRAFT)
    Message.objects.filter(uuid=unlogged.uuid).update(
        created_at=timezone.now() - timedelta(days=30)
    )

    assert retry_failed_emails() == 0

    assert _status(log) == "discarded"
    unlogged.refresh_from_db()
    assert unlogged.status == Message.STATUS_DRAFT
    assert mail.outbox == []


def test_no_max_age_sends_any_email(failing_transport, settings) -> None:
    settings.BASEAPP_EMAIL_LOG_RETRY_MAX_AGE_DAYS = -1
    old = _failed("Old", days_ago=900)
    settings.DJMAIL_REAL_BACKEND = LOCMEM_BACKEND

    assert retry_failed_emails() == 1
    assert _status(old) == "sent"


def test_max_age_counts_from_when_the_message_was_written(failing_transport, settings) -> None:
    settings.BASEAPP_EMAIL_LOG_RETRY_MAX_AGE_DAYS = 1
    log = _failed(days_ago=0.5)
    settings.DJMAIL_REAL_BACKEND = LOCMEM_BACKEND

    assert retry_failed_emails() == 1
    assert _status(log) == "sent"


def test_the_retry_log_counts_the_messages_discarded_as_too_old(
    failing_transport, settings, caplog
) -> None:
    _failed("Past", days_ago=8)
    _failed("Also past", days_ago=9)
    settings.DJMAIL_REAL_BACKEND = LOCMEM_BACKEND

    with caplog.at_level("INFO", logger="baseapp.email_log.tasks"):
        assert retry_failed_emails() == 0

    assert "0 sent, 0 discarded after 3 retries, 2 discarded as too old" in caplog.text

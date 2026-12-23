from email.mime.text import MIMEText
from pathlib import Path

import pytest
from djmail.models import Message

from baseapp.email_log.attachments import read_attachment
from baseapp.email_log.models import get_email_log_model
from baseapp.email_log.services import send_logged

from .helpers import make_email

EmailLog = get_email_log_model()

pytestmark = pytest.mark.django_db


def _send_with_attachments() -> "EmailLog":
    email = make_email()
    email.attach("invoice.pdf", b"%PDF", "application/pdf")
    mime = MIMEText("mime body")
    mime.add_header("Content-Disposition", "attachment", filename="notes.txt")
    email.attach(mime)
    return send_logged(email, idempotency_key=None)


def _drop_pickle(log: "EmailLog") -> None:
    Message.objects.filter(pk=log.message_id).update(data="")
    log.refresh_from_db()


def test_reads_from_djmails_message() -> None:
    log = _send_with_attachments()

    assert read_attachment(log, 0) == ("invoice.pdf", b"%PDF", "application/pdf")
    assert read_attachment(log, 1) == ("notes.txt", b"mime body", "text/plain")


def test_reads_from_the_storage_without_djmails_pickle(attachment_storage: Path) -> None:
    log = _send_with_attachments()
    _drop_pickle(log)

    assert log.get_email_message() is None
    assert read_attachment(log, 0) == ("invoice.pdf", b"%PDF", "application/pdf")
    assert read_attachment(log, 1) == ("notes.txt", b"mime body", "text/plain")


def test_reads_from_the_storage_once_the_message_is_gone(attachment_storage: Path) -> None:
    log = _send_with_attachments()
    Message.objects.filter(pk=log.message_id).delete()
    log.refresh_from_db()

    assert read_attachment(log, 0) == ("invoice.pdf", b"%PDF", "application/pdf")


def test_none_when_nothing_holds_it(attachment_storage: Path) -> None:
    log = _send_with_attachments()

    assert read_attachment(log, 2) is None
    assert read_attachment(log, -1) is None

    _drop_pickle(log)
    (attachment_storage / log.attachments[0]["path"]).unlink()
    assert read_attachment(log, 0) is None


def test_none_without_pickle_or_stored_copy() -> None:
    log = _send_with_attachments()
    _drop_pickle(log)

    assert log.attachments[0] == {
        "name": "invoice.pdf",
        "content_type": "application/pdf",
        "size": 4,
    }
    assert read_attachment(log, 0) is None


def test_unreadable_pickle_falls_back_to_the_storage(attachment_storage: Path) -> None:
    log = _send_with_attachments()
    Message.objects.filter(pk=log.message_id).update(data="not a pickle")
    log.refresh_from_db()

    assert log.get_email_message() is None
    assert read_attachment(log, 0) == ("invoice.pdf", b"%PDF", "application/pdf")


def _email_with_forwarded() -> tuple:
    from email import message_from_bytes

    from django.core import mail
    from django.core.mail import EmailMessage

    forwarded = EmailMessage("Forwarded", "Inner body", "a@example.com", ["b@example.com"])
    stdlib = message_from_bytes(b"Subject: Stdlib\r\n\r\nStdlib body\r\n")
    email = make_email()
    email.attach("fwd.eml", forwarded, "message/rfc822")
    email.attach("stdlib.eml", stdlib, "message/rfc822")
    return email, mail


def test_an_email_attached_to_an_email_is_sent_and_described(attachment_storage: Path) -> None:
    email, mail = _email_with_forwarded()

    log = send_logged(email, idempotency_key=None)

    assert log.status == "sent"
    assert len(mail.outbox) == 1
    forwarded, stdlib = log.attachments
    assert (forwarded["name"], forwarded["content_type"]) == ("fwd.eml", "message/rfc822")
    assert forwarded["size"] > 0
    assert stdlib["size"] > 0
    name, content, content_type = read_attachment(log, 0)
    assert b"Subject: Forwarded" in content and b"Inner body" in content

    # Rebuilt from the storage, the attached emails go out again.
    _drop_pickle(log)
    _, stored, _ = read_attachment(log, 1)
    assert b"Stdlib body" in stored


def test_a_forwarded_mime_part_is_described_with_its_content() -> None:
    from email.mime.message import MIMEMessage

    from django.core.mail import EmailMessage

    inner = EmailMessage("Inner", "Inner body", to=["b@example.com"]).message()
    email = make_email()
    email.attach(MIMEMessage(inner))

    log = send_logged(email, idempotency_key=None)

    (entry,) = log.attachments
    assert entry["content_type"] == "message/rfc822"
    assert entry["size"] > 0
    assert b"Inner body" in read_attachment(log, 0)[1]

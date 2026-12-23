from baseapp.email_log.checks import (
    check_attachment_storage,
    check_retention_by_category,
)


def test_storing_attachments_without_a_storage_warns(settings) -> None:
    settings.BASEAPP_EMAIL_LOG_STORE_ATTACHMENTS = True
    settings.BASEAPP_EMAIL_LOG_ATTACHMENT_STORAGE = None

    assert [warning.id for warning in check_attachment_storage()] == ["baseapp_email_log.W001"]


def test_no_warning_with_a_storage_or_without_storing(settings) -> None:
    settings.BASEAPP_EMAIL_LOG_STORE_ATTACHMENTS = True
    settings.BASEAPP_EMAIL_LOG_ATTACHMENT_STORAGE = "private"
    assert check_attachment_storage() == []

    settings.BASEAPP_EMAIL_LOG_STORE_ATTACHMENTS = False
    settings.BASEAPP_EMAIL_LOG_ATTACHMENT_STORAGE = None
    assert check_attachment_storage() == []


def test_invalid_retention_by_category_warns(settings) -> None:
    settings.BASEAPP_EMAIL_LOG_RETENTION_DAYS_BY_CATEGORY = {"auth": "14", "mfa": -1, "x": True}
    (warning,) = check_retention_by_category()
    assert warning.id == "baseapp_email_log.W002"
    assert "auth" in warning.msg and "mfa" in warning.msg and "'x'" in warning.msg

    settings.BASEAPP_EMAIL_LOG_RETENTION_DAYS_BY_CATEGORY = [("auth", 14)]
    assert [w.id for w in check_retention_by_category()] == ["baseapp_email_log.W002"]


def test_valid_retention_by_category_does_not_warn(settings) -> None:
    settings.BASEAPP_EMAIL_LOG_RETENTION_DAYS_BY_CATEGORY = {"auth": 14, "billing": None, "x": 0}
    assert check_retention_by_category() == []

    settings.BASEAPP_EMAIL_LOG_RETENTION_DAYS_BY_CATEGORY = None
    assert check_retention_by_category() == []


def test_a_logging_backend_without_a_real_backend_warns(settings) -> None:
    from baseapp.email_log.checks import check_real_backend

    del settings.DJMAIL_REAL_BACKEND
    settings.EMAIL_BACKEND = "baseapp.email_log.backends.EmailBackend"
    assert [warning.id for warning in check_real_backend()] == ["baseapp_email_log.W003"]
    settings.EMAIL_BACKEND = "djmail.backends.celery.EmailBackend"
    assert [warning.id for warning in check_real_backend()] == ["baseapp_email_log.W003"]

    # A plain EMAIL_BACKEND is the transport; a real backend is one.
    settings.EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
    assert check_real_backend() == []
    settings.EMAIL_BACKEND = "baseapp.email_log.backends.EmailBackend"
    settings.DJMAIL_REAL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
    assert check_real_backend() == []


def test_an_invalid_retry_max_age_warns(settings) -> None:
    from baseapp.email_log.checks import check_retry_max_age

    for valid in (7, 1, -1):
        settings.BASEAPP_EMAIL_LOG_RETRY_MAX_AGE_DAYS = valid
        assert check_retry_max_age() == []
    for invalid in (0, -2, None, "7"):
        settings.BASEAPP_EMAIL_LOG_RETRY_MAX_AGE_DAYS = invalid
        assert [w.id for w in check_retry_max_age()] == ["baseapp_email_log.W004"]

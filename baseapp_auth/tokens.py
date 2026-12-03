import logging
from math import floor
from typing import Any, Dict

from allauth.headless.tokens.strategies.jwt import (
    JWTTokenStrategy as AllAuthJWTTokenStrategy,
)
from allauth.headless.tokens.strategies.jwt import internal as allauth_jwt
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.http import HttpRequest
from django.utils.module_loading import import_string
from django.utils.timezone import timedelta

from baseapp_core.tokens import TokenGenerator

logger = logging.getLogger(__name__)


class ChangeEmailConfirmTokenGenerator(TokenGenerator):
    key_salt = "change-email"

    def get_signing_value(self, user) -> list[int | str | bool]:
        return [user.id, user.new_email, user.is_new_email_confirmed]

    @property
    def max_age(self) -> int | None:
        if (
            time_delta := getattr(
                settings, "BA_AUTH_CHANGE_EMAIL_CONFIRM_TOKEN_EXPIRATION_TIME_DELTA", None
            )
            or timedelta(days=1)  # default to 1 day
        ) and isinstance(time_delta, timedelta):
            return int(floor(time_delta.total_seconds()))
        raise ImproperlyConfigured(
            "BA_AUTH_CHANGE_EMAIL_CONFIRM_TOKEN_EXPIRATION_TIME_DELTA must be a timedelta"
        )


class ChangeEmailVerifyTokenGenerator(TokenGenerator):
    key_salt = "verify-email"

    def get_signing_value(self, user) -> list[int | str | bool]:
        return [user.id, user.new_email, user.is_new_email_confirmed]

    @property
    def max_age(self) -> int | None:
        if (
            time_delta := getattr(
                settings, "BA_AUTH_CHANGE_EMAIL_VERIFY_TOKEN_EXPIRATION_TIME_DELTA", None
            )
            or timedelta(days=1)  # default to 1 day
        ) and isinstance(time_delta, timedelta):
            return int(floor(time_delta.total_seconds()))
        raise ImproperlyConfigured(
            "BA_AUTH_CHANGE_EMAIL_VERIFY_TOKEN_EXPIRATION_TIME_DELTA must be a timedelta"
        )


class ConfirmEmailTokenGenerator(TokenGenerator):
    key_salt = "confirm_email"

    def get_signing_value(self, user) -> list[int | str]:
        return [user.pk, user.email]

    @property
    def max_age(self) -> int | None:
        if (
            time_delta := getattr(
                settings, "BA_AUTH_CONFIRM_EMAIL_TOKEN_EXPIRATION_TIME_DELTA", None
            )
            or timedelta(days=1)  # default to 1 day
        ) and isinstance(time_delta, timedelta):
            return int(floor(time_delta.total_seconds()))
        raise ImproperlyConfigured(
            "BA_AUTH_CONFIRM_EMAIL_TOKEN_EXPIRATION_TIME_DELTA must be a timedelta"
        )


class PreAuthTokenGenerator(TokenGenerator):
    key_salt = "pre_auth_token"

    def get_signing_value(self, user) -> list[int | str]:
        return [user.pk, user.email]

    @property
    def max_age(self) -> int | None:
        if hasattr(settings, "BA_AUTH_PRE_AUTH_TOKEN_EXPIRATION_TIME_DELTA"):
            _time_delta = settings.BA_AUTH_PRE_AUTH_TOKEN_EXPIRATION_TIME_DELTA
            if not isinstance(_time_delta, timedelta):
                raise ImproperlyConfigured(
                    "BA_AUTH_PRE_AUTH_TOKEN_EXPIRATION_TIME_DELTA must be a timedelta"
                )
            return int(floor(_time_delta.total_seconds()))
        return int(floor(timedelta(days=7).total_seconds()))  # default to 7 days


class ChangeExpiredPasswordTokenGenerator(TokenGenerator):
    key_salt = "change_expired_password_token"

    def get_signing_value(self, user) -> list[int | str]:
        return [user.pk, user.email]

    @property
    def max_age(self) -> int | None:
        if (
            time_delta := getattr(
                settings, "BA_AUTH_CHANGE_EXPIRED_PASSWORD_TOKEN_EXPIRATION_TIME_DELTA", None
            )
            or timedelta(minutes=5)  # default to 5 minutes
        ) and isinstance(time_delta, timedelta):
            return int(floor(time_delta.total_seconds()))
        raise ImproperlyConfigured(
            "BA_AUTH_CHANGE_EXPIRED_PASSWORD_TOKEN_EXPIRATION_TIME_DELTA must be a timedelta"
        )


class AllAuthUserProfileJWTTokenStrategy(AllAuthJWTTokenStrategy):
    """
    AllAuth JWT token strategy that adds user profile data to the response meta field.

    Extends the default response with user data from HEADLESS_JWT_USER_SERIALIZER_CLASS,
    making profile information available in login/signup responses.
    """

    def create_access_token_payload(self, request: HttpRequest) -> Dict[str, Any] | None:
        payload = super().create_access_token_payload(request)
        if payload is None:
            return None

        user = getattr(request, "user", None)
        if not user or not user.is_authenticated:
            return payload

        user_serializer_class_path = getattr(settings, "HEADLESS_JWT_USER_SERIALIZER_CLASS", None)
        if not user_serializer_class_path:
            return payload

        try:
            user_serializer_class = import_string(user_serializer_class_path)
            user_data = user_serializer_class(user).data
            payload.update(user_data)
        except Exception:
            # The token is still valid without the extra claims, so issue it rather than fail login.
            logger.exception(
                "Could not add HEADLESS_JWT_USER_SERIALIZER_CLASS data to the JWT payload"
            )

        return payload

    def refresh_token(self, refresh_token: str) -> tuple[str, str] | None:
        """
        Refuse a refresh token whose session no longer has a valid user.

        A session loses its user when the password changes outside allauth's own flow (its auth
        hash stops matching), or when the user is deactivated or deleted. Allauth 65.14 hands
        that case on as a user of ``None`` and then fails an assertion, which reaches the client
        as a 500. Answer it like any other invalid refresh token, so the client logs out.

        Later allauth releases make this check themselves in ``validate_refresh_token``; drop
        this override once the pinned version includes it.
        """
        validated = allauth_jwt.validate_refresh_token(refresh_token)
        if validated is None or validated[0] is None:
            return None
        return super().refresh_token(refresh_token)

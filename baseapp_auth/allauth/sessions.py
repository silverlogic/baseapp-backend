from typing import TYPE_CHECKING

from allauth.headless.tokens.strategies.jwt.internal import get_token_session
from django.contrib.auth import HASH_SESSION_KEY
from rest_framework.request import Request

from baseapp_auth.rest_framework.authentication import AllAuthJWTTokenAuthentication

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractBaseUser


def refresh_allauth_session_hash(request: Request, user: "AbstractBaseUser") -> None:
    """Keep the caller's allauth session valid after their password changed.

    allauth JWTs are bound to a headless session through the token's ``sid``. Django's
    ``update_session_auth_hash`` would cycle the session key and so kill those tokens, so this
    rewrites the stored auth hash in place instead. It does nothing unless the request was
    authenticated by an allauth JWT.

    Args:
        request: The DRF request. ``request.auth`` holds the allauth JWT payload.
        user: The user whose password was just changed.
    """
    if not isinstance(request.successful_authenticator, AllAuthJWTTokenAuthentication):
        return
    session = get_token_session(request.auth)
    if session is None:
        return
    session[HASH_SESSION_KEY] = user.get_session_auth_hash()
    session.save()

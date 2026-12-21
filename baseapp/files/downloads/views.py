from typing import Any, Callable, Optional

import swapper
from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core import signing
from django.http import HttpResponse
from django.utils.module_loading import import_string
from django.utils.translation import gettext_lazy as _
from rest_framework.authentication import BaseAuthentication, SessionAuthentication
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.negotiation import BaseContentNegotiation
from rest_framework.parsers import BaseParser
from rest_framework.permissions import AllowAny
from rest_framework.renderers import BaseRenderer
from rest_framework.request import Request
from rest_framework.settings import api_settings
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from .registry import UserType, protected_files
from .services import get_protected_object, is_stored, serve_protected_file
from .tickets import ProtectedDownloadTicket

PROFILES_INSTALLED = apps.is_installed("baseapp_profiles")

if PROFILES_INSTALLED:
    from baseapp_profiles.rest_framework import CurrentProfileMixin
else:

    class CurrentProfileMixin:  # type: ignore[no-redef]
        """Without ``baseapp_profiles`` there is no current profile to set."""


INVALID_LINK = _("Invalid download link.")
EXPIRED_LINK = _("This download link has expired.")
STALE_LINK = _("This download link is no longer valid.")
USER_CHECK_DENIED = _("You don't have permission to download this file.")


class IgnoreAcceptNegotiation(BaseContentNegotiation):
    """
    The response is the file, whatever ``Accept`` asks for, so a client naming the file's
    type (``Accept: application/pdf``) is not refused with 406. Errors render with the
    view's first renderer (JSON).
    """

    def select_parser(self, request: Request, parsers: list[BaseParser]) -> Optional[BaseParser]:
        return parsers[0] if parsers else None

    def select_renderer(
        self, request: Request, renderers: list[BaseRenderer], format_suffix: Optional[str] = None
    ) -> tuple[BaseRenderer, str]:
        return renderers[0], renderers[0].media_type


def get_download_user_check() -> Optional[Callable[[UserType, Request], bool]]:
    """``BASEAPP_FILES_DOWNLOAD_TICKET_USER_CHECK``: a callable or its dotted path."""
    check = getattr(settings, "BASEAPP_FILES_DOWNLOAD_TICKET_USER_CHECK", None)
    if isinstance(check, str):
        check = import_string(check)
    return check


def run_download_user_check(user: UserType, request: Request, message: str) -> None:
    """
    Run the project's user check (e.g. "a second factor is required") on a download.

    Raises:
        PermissionDenied: the check refused ``user``.
    """
    check = get_download_user_check()
    if check is not None and not check(user, request):
        raise PermissionDenied(message)


class ProtectedDownloadThrottle(SimpleRateThrottle):
    """
    Per-IP limit on download links, at the DRF rate named ``protected_download``
    (``REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]``). No rate configured: no limit.
    """

    scope = "protected_download"

    def get_rate(self) -> Optional[str]:
        return (api_settings.DEFAULT_THROTTLE_RATES or {}).get(self.scope)

    def get_cache_key(self, request: Request, view: APIView) -> str:
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}


class ProtectedFileDownloadView(CurrentProfileMixin, APIView):
    """
    ``GET {prefix}/{key}/{object_id}``: the file of a registered field, for a caller
    authenticated by the project's DRF authentication (plus the session, so admin links
    work). Access is checked on every request, as the profile the caller acts as, after the
    project's ``BASEAPP_FILES_DOWNLOAD_TICKET_USER_CHECK``.
    """

    # Access is decided by the user check and the registered spec, not by the project's
    # DEFAULT_PERMISSION_CLASSES, which may not suit file downloads (anonymous specs).
    permission_classes = [AllowAny]
    content_negotiation_class = IgnoreAcceptNegotiation
    # No HEAD: it would run `ensure` and send `protected_file_downloaded` for nothing served.
    http_method_names = ["get", "options"]

    def get_authenticators(self) -> list[BaseAuthentication]:
        authenticators = super().get_authenticators()
        if not any(isinstance(auth, SessionAuthentication) for auth in authenticators):
            authenticators.append(SessionAuthentication())
        return authenticators

    def get(self, request: Request, key: str, object_id: str) -> HttpResponse:
        spec = protected_files.get(key)
        if spec is None:
            raise NotFound(_("File not found."))
        run_download_user_check(request.user, request, USER_CHECK_DENIED)
        obj = get_protected_object(spec, request.user, object_id)
        return serve_protected_file(spec, obj, request, request.user, via="session")


class ProtectedFileTicketView(APIView):
    """
    ``GET {prefix}/t/{ticket}``: the file a download link names. The ticket is the only
    credential, so the link opens natively (a new tab, a download) without headers; it is
    bound to the user who minted it, whose access is checked again on every use.
    """

    authentication_classes: list[type[BaseAuthentication]] = []
    permission_classes = [AllowAny]
    throttle_classes = [ProtectedDownloadThrottle]
    content_negotiation_class = IgnoreAcceptNegotiation
    http_method_names = ["get", "options"]  # see ProtectedFileDownloadView

    def get(self, request: Request, ticket: str) -> HttpResponse:
        try:
            payload = ProtectedDownloadTicket.load(ticket)
        except signing.SignatureExpired:
            raise PermissionDenied(EXPIRED_LINK) from None
        except signing.BadSignature:
            raise PermissionDenied(INVALID_LINK) from None

        spec = protected_files.get(payload.get("k"))
        if spec is None:
            raise PermissionDenied(INVALID_LINK)

        user = self.get_ticket_user(payload)
        request.user = user
        run_download_user_check(user, request, STALE_LINK)

        obj = get_protected_object(spec, user, payload.get("o"))
        # A file replaced since the link was minted (even under the same name) is not the one
        # it was minted for. A link minted while nothing was stored, or served while its file
        # was missing, is pinned to the file it met: the one stored then, or the one `ensure`
        # saves while serving it.
        field_file = spec.get_field_file(obj)
        stored = is_stored(field_file)
        if not ProtectedDownloadTicket.check_file(ticket, payload, field_file, stored=stored):
            raise PermissionDenied(STALE_LINK)
        response = serve_protected_file(spec, obj, request, user, via="ticket")
        if not stored:
            ProtectedDownloadTicket.pin_rebuilt(ticket, spec.get_field_file(obj))
        return response

    def get_ticket_user(self, payload: dict[str, Any]) -> UserType:
        """
        The user the ticket was minted for, acting as the profile they used then.

        Raises:
            PermissionDenied: the user is gone or inactive, changed their password, or may no
                longer use the profile the link was minted with.
        """
        if payload.get("u") is None:
            user = AnonymousUser()
        else:
            user = get_user_model()._default_manager.filter(pk=payload["u"]).first()
            if user is None or not user.is_active:
                raise PermissionDenied(STALE_LINK)
        if not ProtectedDownloadTicket.auth_matches(payload, user):
            raise PermissionDenied(STALE_LINK)

        user.current_profile = None
        profile_pk = payload.get("p")
        if profile_pk is not None and user.is_authenticated and PROFILES_INSTALLED:
            # A link minted as a profile only ever acts as that profile: once the user may
            # no longer use it, the link is stale rather than falling back to the account.
            Profile = swapper.load_model("baseapp_profiles", "Profile")
            profile = Profile.objects.filter(pk=profile_pk).first()
            if profile is None or not user.has_perm(
                f"{Profile._meta.app_label}.use_profile", profile
            ):
                raise PermissionDenied(STALE_LINK)
            user.current_profile = profile
        return user

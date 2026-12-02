from collections.abc import Callable
from urllib.parse import urlencode

from allauth.mfa.models import Authenticator
from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.urls import reverse


class AdminRequireMFAMiddleware:
    """Send staff without an active TOTP authenticator to allauth's TOTP enrollment.

    Only applies under the admin index path and when ``BASEAPP_AUTH_ADMIN_REQUIRE_MFA`` is
    true. The enrollment page lives under ``/accounts/``, so the redirect cannot loop.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if self._must_enroll(request):
            query = urlencode({"next": request.get_full_path()}, safe="/")
            return redirect(f"{reverse('mfa_activate_totp')}?{query}")
        return self.get_response(request)

    @staticmethod
    def _must_enroll(request: HttpRequest) -> bool:
        if not getattr(settings, "BASEAPP_AUTH_ADMIN_REQUIRE_MFA", False):
            return False
        if not request.path.startswith(reverse("admin:index")):
            return False
        user = request.user
        if not (user.is_authenticated and user.is_staff):
            return False
        return not Authenticator.objects.filter(
            user=user, type=Authenticator.Type.TOTP
        ).exists()

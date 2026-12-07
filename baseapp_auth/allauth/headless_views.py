import json

from allauth.headless import app_settings as headless_settings
from allauth.headless.account.views import ChangePasswordView
from allauth.headless.constants import Client
from django.core.serializers.json import DjangoJSONEncoder
from django.http import HttpRequest, HttpResponse


class AppChangePasswordView(ChangePasswordView):
    """allauth's headless password change for the ``app`` client, plus a fresh token pair.

    With ``ACCOUNT_LOGOUT_ON_PASSWORD_CHANGE = False`` allauth keeps the caller logged in via
    ``update_session_auth_hash``, which cycles the session key. The JWT ``sid`` claim encodes the
    session key, so the access and refresh tokens the client holds die with the old key. The
    stock response only carries the new ``session_token``, leaving a JWT client unable to
    continue. This view adds the token pair for the new session to the response ``meta`` (same
    keys as login: ``access_token``, ``refresh_token``, plus the user claims baseapp adds).
    """

    def post(self, request: HttpRequest, *args, **kwargs) -> HttpResponse:
        """Run allauth's change, then add the new session's token payload to ``meta`` when minted."""
        response = super().post(request, *args, **kwargs)
        # ``post`` only runs for valid input, so the user is authenticated and the change applied.
        payload = headless_settings.TOKEN_STRATEGY.create_access_token_payload(request)
        if not payload:
            return response
        body = json.loads(response.content)
        body["meta"].update(payload)
        response.content = json.dumps(body, cls=DjangoJSONEncoder)
        return response


app_change_password_view = AppChangePasswordView.as_api_view(client=Client.APP)

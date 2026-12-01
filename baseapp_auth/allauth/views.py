from django.contrib import admin
from django.http import HttpRequest, HttpResponseBase
from django.views.generic.base import RedirectView


class AdminLoginView(RedirectView):
    """Sends ``/admin/login/`` to allauth's login page, except for signed-in non-staff users.

    allauth redirects a user who is already signed in away from its login page (to ``next``,
    usually ``/admin/``), and the admin sends a user without admin access back to
    ``/admin/login/``. Redirecting that user to allauth again would loop forever, so they get
    Django's admin login page instead, which says they are signed in but not authorized and
    offers to sign in with a different account, as the admin did before allauth.
    """

    pattern_name = "account_login"
    query_string = True
    permanent = False

    def dispatch(self, request: HttpRequest, *args, **kwargs) -> HttpResponseBase:
        if request.user.is_authenticated and not admin.site.has_permission(request):
            return admin.site.login(request)
        return super().dispatch(request, *args, **kwargs)

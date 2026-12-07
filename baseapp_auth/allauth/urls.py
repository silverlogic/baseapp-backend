"""
URL patterns for django-allauth admin redirects and headless API.

These URLs redirect Django admin authentication URLs to django-allauth views,
providing a seamless integration between Django admin and allauth.
Also includes headless API endpoints for API-based authentication flows.
"""

from django.urls import include, path, re_path
from django.views.generic.base import RedirectView

from baseapp_auth.allauth.headless_views import app_change_password_view
from baseapp_auth.allauth.views import AdminLoginView

allauth_admin_urls = [
    re_path(r"^admin/login/$", AdminLoginView.as_view()),
    re_path(
        r"^admin/logout/$",
        RedirectView.as_view(pattern_name="account_logout", query_string=True, permanent=True),
    ),
    re_path(
        r"^admin/password_change/$",
        RedirectView.as_view(
            pattern_name="account_change_password", query_string=True, permanent=True
        ),
    ),
    re_path(
        r"^admin/password_change/done/$",
        RedirectView.as_view(pattern_name="admin:index", query_string=True, permanent=True),
    ),
    path("accounts/", include("allauth.urls")),
]

allauth_headless_urls = [
    # Must precede the include: same path as allauth's, but also returns a fresh JWT pair
    # (the password change cycles the session key the tokens are bound to).
    path(
        "_allauth/app/v1/account/password/change",
        app_change_password_view,
        name="app_change_password",
    ),
    path("_allauth/", include("allauth.headless.urls")),
]

urlpatterns = allauth_admin_urls + allauth_headless_urls

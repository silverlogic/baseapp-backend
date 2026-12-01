from django.conf import settings
from django.utils.module_loading import import_string

import baseapp_auth.settings as auth_settings


def test_graphql_auth_settings_are_defined_and_importable() -> None:
    assert import_string(auth_settings.GRAPHQL_WS_CONSUMER)
    assert import_string(auth_settings.GRAPHQL_JWT_AUTHENTICATION_MIDDLEWARE)


def test_login_methods_replace_the_deprecated_authentication_method() -> None:
    assert auth_settings.ACCOUNT_LOGIN_METHODS == {"email"}
    assert not hasattr(auth_settings, "ACCOUNT_AUTHENTICATION_METHOD")
    assert not hasattr(settings, "ACCOUNT_AUTHENTICATION_METHOD")

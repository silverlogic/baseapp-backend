from baseapp_core.settings.env import env

ALLAUTH_AUTHENTICATION_BACKENDS = [
    "allauth.account.auth_backends.AuthenticationBackend",
]

ALLAUTH_HEADLESS_INSTALLED_APPS = [
    "django.contrib.sites",
    "allauth",
    "allauth.account",
    "allauth.headless",
    "allauth.socialaccount",
    "allauth.socialaccount.providers.google",
]

ALLAUTH_HEADLESS_MIDDLEWARE = [
    "allauth.account.middleware.AccountMiddleware",
]

ALLAUTH_ADMIN_SIGNUP_ENABLED = False
ALLAUTH_ADMIN_SOCIAL_LOGIN_ENABLED = False
ALLAUTH_ADMIN_LOCALE_SELECTOR_ENABLED = False

ALLAUTH_CORS_HEADERS = [
    "X-Session-Token",
]

# How allauth finds the client IP its rate limits are keyed on. It ignores X-Forwarded-For unless
# told how many proxies in front of the app are yours, and otherwise uses REMOTE_ADDR. Behind a
# load balancer that is the balancer's address, so every user would share one rate limit. Set one
# of the two per deployment. See "Client IP behind a proxy" in the README.
ALLAUTH_TRUSTED_PROXY_COUNT = env("ALLAUTH_TRUSTED_PROXY_COUNT", default=0)
ALLAUTH_TRUSTED_CLIENT_IP_HEADER = env("ALLAUTH_TRUSTED_CLIENT_IP_HEADER", default=None)

ACCOUNT_USER_MODEL_USERNAME_FIELD = None
ACCOUNT_SIGNUP_FIELDS = ["email*", "password1*", "password2*"]
ACCOUNT_SIGNUP_FORM_CLASS = "baseapp_auth.allauth.account.forms.CustomAllauthSignupForm"
ACCOUNT_LOGIN_METHODS = {"email"}
ACCOUNT_EMAIL_VERIFICATION = "none"
ACCOUNT_ADAPTER = "baseapp_auth.allauth.account.adapter.AccountAdapter"
ACCOUNT_LOGIN_ON_PASSWORD_RESET = True

# GraphQL auth wiring, read by the project's ASGI router and GRAPHENE["MIDDLEWARE"]
# (see "GraphQL" in the README). The allauth classes also accept SimpleJWT tokens.
GRAPHQL_WS_CONSUMER = "baseapp_auth.graphql.consumers.GraphqlWsAllAuthJWTAuthenticatedConsumer"
GRAPHQL_JWT_AUTHENTICATION_MIDDLEWARE = (
    "baseapp_auth.graphql.middlewares.AllauthJWTTokenAuthentication"
)

HEADLESS_TOKEN_STRATEGY = "baseapp_auth.tokens.AllAuthUserProfileJWTTokenStrategy"
HEADLESS_JWT_PRIVATE_KEY = env("HEADLESS_JWT_PRIVATE_KEY")
HEADLESS_JWT_PUBLIC_KEY = env("HEADLESS_JWT_PUBLIC_KEY")
HEADLESS_JWT_ACCESS_TOKEN_EXPIRES_IN = 300
HEADLESS_JWT_REFRESH_TOKEN_EXPIRES_IN = 86400
HEADLESS_JWT_AUTHORIZATION_HEADER_SCHEME = "Bearer"
HEADLESS_JWT_STATEFUL_VALIDATION_ENABLED = True
HEADLESS_JWT_ROTATE_REFRESH_TOKEN = True
HEADLESS_JWT_ALGORITHM = "RS256"
HEADLESS_JWT_USER_SERIALIZER_CLASS = (
    "baseapp_auth.rest_framework.users.serializers.UserBaseSerializer"
)

SIMPLE_JWT = {
    "TOKEN_OBTAIN_SERIALIZER": "baseapp_auth.rest_framework.jwt.serializers.BaseJwtLoginSerializer",
    "TOKEN_REFRESH_SERIALIZER": "baseapp_auth.rest_framework.jwt.serializers.BaseJwtRefreshSerializer",
    "ALGORITHM": HEADLESS_JWT_ALGORITHM,
    "VERIFYING_KEY": HEADLESS_JWT_PUBLIC_KEY,
    "SIGNING_KEY": HEADLESS_JWT_PRIVATE_KEY,
    "AUTH_HEADER_TYPES": (HEADLESS_JWT_AUTHORIZATION_HEADER_SCHEME,),
    "UPDATE_LAST_LOGIN": True,
    "USER_ID_CLAIM": "sub",
}

JWT_CLAIM_SERIALIZER_CLASS = "baseapp_auth.rest_framework.users.serializers.UserBaseSerializer"

# Social Account Configuration
SOCIALACCOUNT_AUTO_SIGNUP = True
SOCIALACCOUNT_EMAIL_VERIFICATION = "none"
SOCIALACCOUNT_EMAIL_REQUIRED = True
SOCIALACCOUNT_QUERY_EMAIL = True

# Google Provider Configuration
SOCIALACCOUNT_PROVIDERS = {
    "google": {
        "SCOPE": ["profile", "email"],
        "AUTH_PARAMS": {"access_type": "online"},
        # For AllAuth Headless with provider/token endpoint,
        # we don't use PKCE as we're sending id_token directly
        "OAUTH_PKCE_ENABLED": False,
        # Enable token verification
        "VERIFIED_EMAIL": True,
        # When enabled, allows login when Google email matches an existing local user (no linked social account)
        "EMAIL_AUTHENTICATION": False,
    }
}

# List of Django app labels for which permissions should be hidden/ignored.
# Expected format: a list of strings, each string being an app label as used in INSTALLED_APPS.
# Example:
#     PERMISSIONS_HIDE_APPS = ["auth", "contenttypes"]
PERMISSIONS_HIDE_APPS = []

# List of fully qualified model names for which permissions should be hidden/ignored.
# Expected format: a list of strings in the form "<app_label>.<model_name>" (lowercase model name).
# Example:
#     PERMISSIONS_HIDE_MODELS = ["auth.permission", "contenttypes.contenttype"]
PERMISSIONS_HIDE_MODELS = []

# Dotted path (or class) of the MFAPolicy subclass the MFA views ask before a method is deactivated
# or made primary. The default allows every change. See "MFA policy" in the README.
BASEAPP_AUTH_MFA_POLICY = "baseapp_auth.rest_framework.mfa.policy.MFAPolicy"

# MFA views to use instead of the defaults, keyed by the names in
# `baseapp_auth.rest_framework.mfa.views.DEFAULT_MFA_VIEWS`; values are classes or dotted paths.
# Read once, when `baseapp_auth.rest_framework.urls.mfa` is imported.
# Example:
#     BASEAPP_AUTH_MFA_VIEWS = {"activate": "myproject.users.mfa.PhoneCheckingActivationView"}
BASEAPP_AUTH_MFA_VIEWS = {}

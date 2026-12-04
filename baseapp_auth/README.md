# BaseApp Auth

## Usage

This project includes:

- API endpoints for authentication and account management
- default User model

### Abstract user model

`AbstractUser` is an abstract Django user model implementation. It provides a default implementation of `User` model and can be extended in the target Django app. The attached [test project](testproject/) contains a concrete implementation of User class for demo purposes.

### Authentication endpoints

In the `rest_framework/` directory you can find a implementation of account-related endpoints: login, signup, forgot-passowrd, change-email. Authentication (login) is implemented in a few different modes that can be picked depending on project preference/requirements. In [testproject/urls.py](testproject/urls.py) you'll find DRF routing set up for each of supported modes with unit tests for each mode:

- Authentication with Simple AuthToken (deprecated for headless clients)
- Authentication with JWT (deprecated - use allauth.headless instead)
- Authentication with MFA and Simple AuthToken
- Authentication with MFA and JWT

#### Users

`GET /v1/users/me` and `GET /v1/users/<id>` return the user. When the user reads their own record the
response also has the private fields (`email`, `first_name`, `last_name`, `preferred_language`, ...);
other users only see `id`, `profile` and `phone_number`. A user updates their own record with
`PATCH /v1/users/<id>`, e.g. `{"first_name": "Ada", "last_name": "Lovelace"}`. The profile name
follows the user's name, and the response already carries the new profile name.

#### MFA endpoints

MFA is built on [django-trench](https://github.com/merixstudio/django-trench). With the MFA routes
mounted under `/v1/auth/mfa/` (as the auth plugin does), the endpoints are:

| Method | Path | Auth | Body | What it does |
|---|---|---|---|---|
| POST | `/v1/auth/mfa/login` | none | `email`, `password` | Login step 1. Sends a code through the user's primary method and returns `ephemeral_token` and `method`; returns the auth token straight away when the user has no MFA method. |
| POST | `/v1/auth/mfa/login/code` | none | `ephemeral_token`, `code` | Login step 2. Returns the auth token. |
| POST | `/v1/auth/mfa/jwt/login` | none | `email`, `password` | Same as step 1, for JWT. |
| POST | `/v1/auth/mfa/jwt/login/code` | none | `ephemeral_token`, `code` | Same as step 2; returns `access` and `refresh`. |
| POST | `/v1/auth/mfa/code/request/` | user | `method` (optional, defaults to the primary method) | Sends a new code to a signed-in user, e.g. before deactivating a method or changing the primary one. `GET` is not allowed. |
| POST | `/v1/auth/mfa/<method>/activate/` | user | | Starts activating `method` (sends a code, or returns the QR link for `app`). |
| POST | `/v1/auth/mfa/<method>/activate/confirm/` | user | `code` | Activates `method` and returns its `backup_codes`. |
| POST | `/v1/auth/mfa/<method>/deactivate/` | user | `code` (see below) | Deactivates `method`. |
| POST | `/v1/auth/mfa/<method>/codes/regenerate/` | user | `code` | Returns new `backup_codes`. |
| POST | `/v1/auth/mfa/change-primary-method/` | user | `method`, `code` (of the new method) | Makes `method` the primary one. |
| GET | `/v1/auth/mfa/user-active-methods/` | user | | Lists the user's active methods. |
| GET | `/v1/auth/mfa/config/` | none | | The available methods and trench's code settings. |

The login code is sent by login step 1. `code/request/` needs a signed-in user, so during login a new
code is requested by posting the credentials to step 1 again.

#### MFA signals

`baseapp_auth.rest_framework.mfa.signals` has a signal for each change a user can make. They are sent
after the change succeeds, with `sender` set to the view class and the keyword arguments `user`,
`method` (the method name, e.g. `"app"`) and `request`:

- `mfa_method_activated`: a method's activation was confirmed.
- `mfa_method_deactivated`: a method was deactivated.
- `mfa_primary_method_changed`: another method became primary; also sends `previous_method`
  (`None` when there was none). Not sent when the request names the method that is already primary.
- `mfa_backup_codes_regenerated`: a method's backup codes were regenerated.

```py
import logging

from django.dispatch import receiver

from baseapp_auth.rest_framework.mfa.signals import mfa_method_deactivated

logger = logging.getLogger(__name__)


@receiver(mfa_method_deactivated)
def log_mfa_deactivation(sender, user, method, request, **kwargs):
    logger.info("User %s deactivated MFA method %s", user.pk, method)
```

#### MFA policy

The deactivate and change-primary views ask a policy first. Point `BASEAPP_AUTH_MFA_POLICY` at a
subclass of `baseapp_auth.rest_framework.mfa.policy.MFAPolicy`:

- `is_required(user) -> bool`: whether the user must keep MFA on. Default `False`.
- `can_deactivate(user, method) -> (bool, reason)`: by default refuses only when `is_required(user)`
  is true and `method` is the user's last active method.
- `can_change_primary(user, method) -> (bool, reason)`: default allows.

A refusal is a `400` with `{"non_field_errors": [reason]}`. When `is_required(user)` is true, the
deactivate view also requires a `code` of the method (or a backup code), even if trench's
`CONFIRM_DISABLE_WITH_CODE` is off. The default policy allows everything, as before.

The views lock the user's MFA methods (`SELECT ... FOR UPDATE`) before asking the policy and keep
the lock until the change is saved, so two requests at once can't both remove a method and leave a
user who must keep MFA with none. A refused change doesn't use up the backup code it was sent with.
`is_required` can be called more than once per request: keep it cheap, and give the same answer
for the same user.

```py
# settings.py
BASEAPP_AUTH_MFA_POLICY = "myproject.users.mfa.StaffMFAPolicy"

# myproject/users/mfa.py
from baseapp_auth.rest_framework.mfa.policy import MFAPolicy


class StaffMFAPolicy(MFAPolicy):
    def is_required(self, user):
        return user.is_staff
```

#### Replacing an MFA view

`baseapp_auth.rest_framework.urls.mfa` reads its views from `BASEAPP_AUTH_MFA_VIEWS`, so you can
subclass one view and keep the URL list. The keys are `activate`, `activate_confirm`, `deactivate`,
`regenerate_codes`, `request_code`, `config`, `user_active_methods` and `change_primary_method`; the
values are classes or dotted paths. Unknown keys raise `ImproperlyConfigured`.

```py
BASEAPP_AUTH_MFA_VIEWS = {
    "activate": "myproject.users.mfa.PhoneCheckingActivationView",
}
```

Subclass the defaults in `baseapp_auth.rest_framework.mfa.views` (or trench's views for `activate`,
`request_code`, `config` and `user_active_methods`) so the signals and the policy keep working.

The setting is read once, when `baseapp_auth.rest_framework.urls.mfa` is imported. Changing it later,
including with `override_settings` in tests, doesn't change the mounted views; call
`baseapp_auth.rest_framework.urls.mfa.get_urlpatterns()` to build the URLs from the current value.

#### Headless AllAuth API Endpoints

**⚠️ IMPORTANT: We now use the official `allauth.headless` module for headless authentication.**

**Dependency note:** Install `django-allauth[headless,headless-spec]`.

- `headless` enables the headless API endpoints
- `headless-spec` provides the headless social-account specification used by provider token auth flows (for example, Google OAuth via `POST /v1/_allauth/app/v1/auth/provider/token`)

The package provides headless authentication endpoints using django-allauth's official headless module (`allauth.headless`). These endpoints use OAuth2-style JWT tokens (access and refresh tokens) and are designed for frontend applications.

**Official AllAuth Headless Endpoints (Recommended):**

- `POST /v1/_allauth/app/v1/auth/signup` - User registration (signup)
- `POST /v1/_allauth/app/v1/auth/login` - User login
- `DELETE /v1/_allauth/app/v1/auth/session` - User logout
- `POST /v1/_allauth/app/v1/tokens/refresh` - Token refresh
- `POST /v1/_allauth/app/v1/auth/password/request` - Request password reset

**⚠️ Legacy Custom Endpoints (Deprecated):**

The following custom endpoints are deprecated and will be removed in a future version:

- `POST /v1/register` - Use `/v1/_allauth/app/v1/auth/signup` instead
- `POST /v1/auth/jwt/login` - Use `/v1/_allauth/app/v1/auth/login` instead
- `POST /v1/auth/jwt/refresh` - Use `/v1/_allauth/app/v1/tokens/refresh` instead

**OAuth2 Flow:**

The implementation follows OAuth2-style token flow:

1. **Signup/Login**: Client receives access token (short-lived, ~5 minutes) and refresh token (long-lived, ~1 day)
2. **API Requests**: Client includes access token in `Authorization: Bearer <token>` header
3. **Token Refresh**: When access token expires, client exchanges refresh token for new tokens
4. **Logout**: Client calls logout endpoint, which invalidates tokens

**Token Lifecycle:**

- Access tokens are short-lived (default: 5 minutes) and used for API authentication
- Refresh tokens are long-lived (default: 1 day) and used to obtain new access tokens
- Tokens are invalidated on logout via session deletion (stateful validation enabled)
- When refresh tokens are rotated, old tokens are invalidated

**Configuration:**

```python
from baseapp_auth.settings import (
    ACCOUNT_ADAPTER,
    ACCOUNT_LOGIN_METHODS,
    ACCOUNT_EMAIL_VERIFICATION,
    ACCOUNT_SIGNUP_FIELDS,
    ACCOUNT_SIGNUP_FORM_CLASS,
    ACCOUNT_USER_MODEL_USERNAME_FIELD,
    ALLAUTH_ADMIN_LOCALE_SELECTOR_ENABLED,
    ALLAUTH_ADMIN_SIGNUP_ENABLED,
    ALLAUTH_ADMIN_SOCIAL_LOGIN_ENABLED,
    HEADLESS_JWT_ACCESS_TOKEN_EXPIRES_IN,
    HEADLESS_JWT_AUTHORIZATION_HEADER_SCHEME,
    HEADLESS_JWT_PRIVATE_KEY,
    HEADLESS_JWT_REFRESH_TOKEN_EXPIRES_IN,
    HEADLESS_JWT_ROTATE_REFRESH_TOKEN,
    HEADLESS_JWT_STATEFUL_VALIDATION_ENABLED,
    HEADLESS_JWT_USER_SERIALIZER_CLASS,
    HEADLESS_TOKEN_STRATEGY,
    SIMPLE_JWT,
)

# The auth plugin (baseapp_auth/plugin.py) contributes the allauth INSTALLED_APPS and a
# "baseapp_auth" slot for MIDDLEWARE and AUTHENTICATION_BACKENDS. Pull the slots in where
# you want them:
MIDDLEWARE += [
    *plugin_registry.get("MIDDLEWARE", "baseapp_auth"),
    # ...
]

AUTHENTICATION_BACKENDS = [
    *plugin_registry.get("AUTHENTICATION_BACKENDS", "baseapp_auth"),
    "django.contrib.auth.backends.ModelBackend",
    "baseapp_auth.permissions.UsersPermissionsBackend",
]

SITE_ID = 1
ACCOUNT_LOGIN_REDIRECT_URL = "admin:index"
ACCOUNT_LOGOUT_REDIRECT_URL = "account_login"
ACCOUNT_PASSWORD_CHANGE_REDIRECT_URL = "account_change_password_done"

HEADLESS_FRONTEND_URLS = {
    "account_confirm_email": f"{FRONT_URL}/confirm-email/{{key}}",
    "account_reset_password_from_key": f"{FRONT_URL}/forgot-password/{{key}}",
    "account_signup": f"{FRONT_URL}/signup",
}
```

Generate and configure JWT private and public keys:

```bash
openssl genpkey -algorithm RSA -out private_key.pem -pkeyopt rsa_keygen_bits:2048
openssl rsa -pubout -in private_key.pem -out public_key.pem

cat private_key.pem
cat public_key.pem
```

Add to `.env`:

```bash
HEADLESS_JWT_PRIVATE_KEY="-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBg...\n-----END PRIVATE KEY-----"
HEADLESS_JWT_PUBLIC_KEY="-----BEGIN PUBLIC KEY-----\nMIIBIjANBgkqhki...\n-----END PUBLIC KEY-----"
```

**Important**: A valid private key is required. The headless endpoints will fail with a 500 error if the key is missing or invalid.

**Client IP behind a proxy:**

allauth rate-limits login, signup and password reset per client IP (for example 10 failed logins
a minute). It ignores `X-Forwarded-For` unless told which proxies to trust, and otherwise uses
`REMOTE_ADDR`. Behind a load balancer or nginx that is the proxy's address, so all users share one
limit and a handful of failed logins can lock everyone out. Set one of these in every deployed
environment (both are read from the environment by `baseapp_auth.settings`):

```bash
# The number of proxies you control in front of the app: 1 for nginx alone, 2 for a load balancer
# in front of nginx. The client IP is taken that many entries from the end of X-Forwarded-For.
ALLAUTH_TRUSTED_PROXY_COUNT=1

# Or, when a trusted proxy puts the client IP in a header of its own:
ALLAUTH_TRUSTED_CLIENT_IP_HEADER="CF-Connecting-IP"
```

A count higher than the number of entries the header really carries makes allauth raise
`ImproperlyConfigured` on the request, so set it to what the environment actually has. Leave both
unset for local development.

URLs: the auth plugin mounts `_allauth/` under `v1/` (through `plugin_registry.get_all_v1_urlpatterns()`)
when `allauth.headless` is installed, and `accounts/` plus the admin login/logout/password-change
redirects at the root (through `plugin_registry.get_all_urlpatterns()`) when `allauth` is installed.
Put `*plugin_registry.get_all_urlpatterns()` at the top of your root `urlpatterns`, before
`admin/` and any catch-all (e.g. wagtail): otherwise Django's admin login answers `/admin/login/`
and the catch-all swallows `/accounts/`.

**Using the API:**

Authenticated requests use JWT access tokens:

```http
Authorization: Bearer eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9...
```

When access token expires, exchange refresh token for new tokens via `/v1/_allauth/app/v1/tokens/refresh`.

**Configure REST Framework:**

The template includes `AllAuthJWTTokenAuthentication` in `REST_FRAMEWORK` by default. If setting up from scratch, add it to your `settings/base.py`:

```python
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "baseapp_auth.rest_framework.authentication.AllAuthJWTTokenAuthentication",
        "rest_framework_simplejwt.authentication.JWTAuthentication",
        "rest_framework.authentication.TokenAuthentication",
        "rest_framework.authentication.SessionAuthentication",
        # Add other authentication classes as needed
    ),
    # ... other REST_FRAMEWORK settings
}
```

Use `baseapp_auth.rest_framework.authentication.AllAuthJWTTokenAuthentication` rather than allauth's
`JWTTokenAuthentication` in the defaults: allauth's class rejects any `Bearer` token it didn't issue,
so SimpleJWT tokens would never reach `JWTAuthentication`. The baseapp class steps aside instead, so
both strategies work side by side.

**Protect DRF endpoints:**

For individual views, you can specify authentication classes:

```python
from allauth.headless.contrib.rest_framework.authentication import JWTTokenAuthentication
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

class YourAPIView(APIView):
    authentication_classes = [JWTTokenAuthentication]
    permission_classes = [IsAuthenticated]
```

Or rely on the default authentication classes configured in `REST_FRAMEWORK`.

See [django-allauth documentation](https://docs.allauth.org/en/dev/headless/) for more details.

### GraphQL

#### WebSocket Consumer

`GRAPHQL_WS_CONSUMER` is defined in `baseapp_auth.settings` (available through `from baseapp_auth.settings import *`) and defaults to the allauth consumer, which validates allauth access tokens and falls back to SimpleJWT:

```python
GRAPHQL_WS_CONSUMER = "baseapp_auth.graphql.consumers.GraphqlWsAllAuthJWTAuthenticatedConsumer"
```

Route it from your ASGI app with `import_string(settings.GRAPHQL_WS_CONSUMER).as_asgi()`. Set it to `baseapp_core.graphql.consumers.GraphqlWsJWTAuthenticatedConsumer` for SimpleJWT only.

#### JWT Authentication Middleware

`GRAPHQL_JWT_AUTHENTICATION_MIDDLEWARE` is defined in `baseapp_auth.settings` too and defaults to the allauth middleware:

```python
GRAPHQL_JWT_AUTHENTICATION_MIDDLEWARE = "baseapp_auth.graphql.middlewares.AllauthJWTTokenAuthentication"
```

Add it to `GRAPHENE["MIDDLEWARE"]`. It authenticates allauth access tokens and hands any other Bearer token to SimpleJWT, so allauth and SimpleJWT clients both resolve `me` over GraphQL, as they do over REST. A token neither accepts is rejected. DRF `Token` headers pass through to `baseapp_core.graphql.TokenAuthentication` if that is configured.

The core `baseapp_core.graphql.JWTAuthentication` and `TokenAuthentication` middlewares leave a request alone when an earlier middleware already authenticated it, so stacking them with this one is safe. Remember that Graphene runs `MIDDLEWARE` in reverse: the last entry runs first.

#### PermissionsInterface

When your `DjangoObjectType` implements `PermissionsInterface` you are able to query for object-level permissions:

```graphql
query {
  page(id: 1) {
    canDelete: hasPerm(perm: "delete")
    canChange: hasPerm(perm: "change")
  }
}
```

### Utilities

## Demo

There is a [test project](testproject/) with a complete demo set up.

## Installation

Install in your environment:

```bash
pip install baseapp-backend[auth]
```

### Settings

Add the app to your project INSTALLED_APPS:

```py
INSTALLED_APPS = [
    ...
    "baseapp_auth",
]
```

Set the Django auth user model to the concrete model of your app:

```py
AUTH_USER_MODEL = "testapp.User"
```

If you want to use JWT authentication, add the corresponding authentication backend:

```py
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "rest_framework_simplejwt.authentication.JWTAuthentication",
        # ...
    )
}
```

I you want to use JWT authentication, set the related JWT settings (e.g. the claims serializer):

```py
SIMPLE_JWT = {
    # It will work instead of the default serializer(TokenObtainPairSerializer).
    "TOKEN_OBTAIN_SERIALIZER": "testproject.testapp.rest_framework.jwt.serializers.MyTokenObtainPairSerializer",
    # ...
}
JWT_CLAIM_SERIALIZER_CLASS = "baseapp_auth.rest_framework.users.serializers.UserBaseSerializer"
```

We override some settings from the Simple JWT library by default to make some baseapp features work properly. They look like the following:

```py
SIMPLE_JWT = {
    "TOKEN_OBTAIN_SERIALIZER": "baseapp_auth.rest_framework.jwt.serializers.BaseJwtLoginSerializer",
    "TOKEN_REFRESH_SERIALIZER": "baseapp_auth.rest_framework.jwt.serializers.BaseJwtRefreshSerializer",
}

JWT_CLAIM_SERIALIZER_CLASS = "baseapp_auth.rest_framework.users.serializers.UserBaseSerializer"
```

However, any setting defined on the project will take precedence over the default ones.

There is a constance config for password expiration interval:

```py
CONSTANCE_CONFIG = OrderedDict(
    [
        (
            "USER_PASSWORD_EXPIRATION_INTERVAL",
            (
                0,
                "The time interval (in days) after which a user will need to reset their password.",
            ),
        ),
    ]
)
```

There is an optional scheduled task that can be configured for notifying that the user's password has expired:

```py
CELERY_BEAT_SCHEDULE = {
    "notify_is_password_expired": {
        "task": "baseapp_auth.tasks.notify_users_is_password_expired",
        "schedule": "...",
        "options": "...",
    },
}
```

## Social Authentication with Google

### Configuration

Google OAuth is configured in `settings.py` with the following settings:

```python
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
    }
}
```

### Key Settings Explained

- **SOCIALACCOUNT_AUTO_SIGNUP**: Automatically creates user account on first Google login
- **SOCIALACCOUNT_EMAIL_VERIFICATION**: Set to "none" - email is already verified by Google
- **SOCIALACCOUNT_EMAIL_REQUIRED**: Google must provide email in OAuth response
- **SOCIALACCOUNT_QUERY_EMAIL**: Request email scope from Google
- **OAUTH_PKCE_ENABLED**: Disabled because AllAuth headless sends id_token directly instead of using authorization code flow
- **VERIFIED_EMAIL**: Skip additional email verification since Google already verified it

### Google OAuth Provider Setup

Before using Google OAuth, you need to:

1. Create a Google OAuth application in [Google Cloud Console](https://console.cloud.google.com/)
2. Get Client ID and Client Secret
3. Add the Google social application in Django admin:
   - Go to `Admin > Social Applications > Add Social Application`
   - Provider: Google
   - Name: Google
   - Client ID: `<your-client-id>`
   - Secret key: `<your-client-secret>`
   - Sites: Select your site
4. After adding `allauth.socialaccount` and the Google provider to `INSTALLED_APPS`, run database migrations so the social account tables are created:
   ```bash
   python manage.py migrate

### Frontend Integration

On the frontend, use the Google OAuth id_token with the AllAuth endpoint:

```http
POST /v1/_allauth/app/v1/auth/signup HTTP/1.1

{
  "provider": "google",
  "id_token": "<google-id-token>"
}
```

Or for login (if user already exists):

```http
POST /v1/_allauth/app/v1/auth/login HTTP/1.1

{
  "provider": "google",
  "id_token": "<google-id-token>"
}
```

After successful signup/login, the response includes access and refresh tokens:

```json
{
  "meta": {
    "access_token": "<jwt-access-token>",
    "refresh_token": "<jwt-refresh-token>",
    "isEmailVerified": true,
    "sessionToken": "<session-token>"
  }
}
```

## How to develop

General development instructions can be found in [main README](..#testing)

## Other Settings

```py
BA_AUTH_PRE_AUTH_TOKEN_EXPIRATION_TIME_DELTA: datetime.timedelta
BA_AUTH_CHANGE_EXPIRED_PASSWORD_TOKEN_EXPIRATION_TIME_DELTA: datetime.timedelta
BA_AUTH_CONFIRM_EMAIL_TOKEN_EXPIRATION_TIME_DELTA: datetime.timedelta
BA_AUTH_CHANGE_EMAIL_VERIFY_TOKEN_EXPIRATION_TIME_DELTA: datetime.timedelta
BA_AUTH_CHANGE_EMAIL_CONFIRM_TOKEN_EXPIRATION_TIME_DELTA: datetime.timedelta
BASEAPP_AUTH_MFA_POLICY: str  # dotted path to an MFAPolicy subclass, see "MFA policy"; default allows all
BASEAPP_AUTH_MFA_VIEWS: dict[str, str | type]  # see "Replacing an MFA view"; default {}
```

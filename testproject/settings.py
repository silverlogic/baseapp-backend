import os

from celery.schedules import crontab
from django.utils.translation import gettext_lazy as _

from baseapp_core.plugins import plugin_registry
from baseapp_core.tests.settings import *  # noqa
from baseapp_wagtail.settings import *  # noqa
from baseapp_wagtail.settings import (
    WAGTAIL_INSTALLED_APPS,
    WAGTAIL_INSTALLED_INTERNAL_APPS,
    WAGTAIL_MIDDLEWARE,
)

# Application definition
INSTALLED_APPS += [
    "channels",
    "graphene_django",
    "django_quill",
    "social_django",
    "rest_social_auth",
    "trench",
    "rest_framework_simplejwt",
    "push_notifications",
    "baseapp_profiles",
    "baseapp_reactions",
    "baseapp_reports",
    "baseapp_pages",
    "baseapp_comments",
    "baseapp_mentions",
    "baseapp_auth",
    "baseapp_auth.impersonation",
    "baseapp_referrals",
    "baseapp_follows",
    "baseapp_blocks",
    "baseapp.activity_log",
    "baseapp_notifications",
    "baseapp_ratings",
    "baseapp_payments",
    "baseapp_message_templates",
    "baseapp_url_shortening",
    "baseapp_organizations",
    "baseapp_chats",
    "baseapp_e2e",
    "baseapp_social_auth",
    "baseapp_social_auth.cache",
    "baseapp.content_feed",
    "baseapp.files",
    "baseapp_pdf",
    "baseapp_api_key",
    *WAGTAIL_INSTALLED_APPS,
    *WAGTAIL_INSTALLED_INTERNAL_APPS,
    "testproject.users",
    "testproject.testapp",
    "testproject.plugin_test_app",
    "testproject.comments",
    "testproject.profiles",
    "testproject.reactions",
    "testproject.content_feed",
    "testproject.files",
    "testproject.follows",
    "testproject.blocks",
    "testproject.base",
    "testproject.e2e",
    "testproject.ratings",
    "testproject.reports",
    "testproject.pages",
    "testproject.organizations",
    "testproject.payments",
    "testproject.referrals",
    "testproject.notifications",
    "testproject.social.chats",
    "testproject.social.mentions",
    "testproject.impersonation",
    "baseapp_wagtail.tests",
]

# N+1 scan (baseapp_core.n_plus_one): off in a normal run and in CI, where the gate is the
# query-count tests. NPLUSONE_REPORT=1 turns it on: an "N+1 report (zeal)" section at the end of
# the run lists each N+1 with its hits and tests, and nothing fails. See baseapp_core/README.md.
if os.environ.get("NPLUSONE_REPORT") == "1":
    INSTALLED_APPS += ["zeal", "baseapp_core.n_plus_one"]
    MIDDLEWARE = ["zeal.middleware.zeal_middleware"] + MIDDLEWARE
    ZEAL_RAISE = False

plugin_registry.load_from_installed_apps(installed_apps=INSTALLED_APPS)

INSTALLED_APPS += plugin_registry.get("INSTALLED_APPS")

MIDDLEWARE += [
    # Slotted: use get("MIDDLEWARE", "slot_name") for explicit order; if plugin disabled, [].
    *plugin_registry.get("MIDDLEWARE", "baseapp_profiles"),
    "baseapp_core.middleware.HistoryMiddleware",
    *plugin_registry.get("MIDDLEWARE", "baseapp_impersonation"),
    *WAGTAIL_MIDDLEWARE,
]

GRAPHENE["MIDDLEWARE"] = (
    (
        # Slotted: use get("GRAPHENE__MIDDLEWARE", "slot_name") for explicit order; if plugin disabled, [].
        # Graphene runs the last-listed middleware first, so these run after authentication.
        *plugin_registry.get("GRAPHENE__MIDDLEWARE", "baseapp_profiles"),
        *plugin_registry.get("GRAPHENE__MIDDLEWARE", "baseapp_impersonation"),
    )
    + GRAPHENE["MIDDLEWARE"]
    + ("baseapp_core.graphql.JWTAuthentication",)
)

ROOT_URLCONF = "testproject.urls"

# Auth
AUTH_USER_MODEL = "users.User"

LANGUAGE_CODE = "en"
LANGUAGES = [("en", _("English")), ("es", _("Spanish")), ("pt", _("Portuguese"))]

# Defaults for `makemessages` when run inside a package directory (scripts/i18n/makemessages.sh).
BA_MAKEMESSAGES_DEFAULTS = {
    "extensions": ["html", "txt", "py", "j2"],
    "ignore_patterns": ["tests", "migrations"],
    "add_location": "file",
    "no_obsolete": True,
}

# Celery
CELERY_BROKER_URL = "memory:///"
CELERY_RESULT_BACKEND = "cache+memory:///"
CELERY_TASK_ALWAYS_EAGER = True
CELERY_TASK_EAGER_PROPAGATES = True
CELERY_TASK_ROUTES = {
    "baseapp_cloudflare_stream_field.tasks.refresh_from_cloudflare": {
        "exchange": "default",
        "routing_key": "default",
    },
    "baseapp_cloudflare_stream_field.tasks.generate_download_url": {
        "exchange": "default",
        "routing_key": "default",
    },
}
CELERY_BEAT_SCHEDULE = {
    "notify_is_password_expired": {
        "task": "baseapp_auth.tasks.notify_users_is_password_expired",
        "schedule": crontab(hour=7, minute=7),
        "options": {"expires": 60 * 60 * 11},
    },
}

# Cloudflare
CLOUDFLARE_ACCOUNT_ID = "023e105f4ecef8ad9ca31a8372d0c353"
CLOUDFLARE_API_TOKEN = "1234567890abcdef1234567890abcdef"
CLOUDFLARE_AUTH_EMAIL = ""
CLOUDFLARE_VIDEO_AUTOMATIC_TRIM = True
CLOUDFLARE_VIDEO_TRIM_DURATION_SECONDS = 10

AUTHENTICATION_BACKENDS = [
    # Slotted: use get("AUTHENTICATION_BACKENDS", "slot_name") for explicit order; if plugin disabled, [].
    # The impersonation backend refuses permissions, so it must come before any that grant.
    *plugin_registry.get("AUTHENTICATION_BACKENDS", "baseapp_impersonation"),
    "django.contrib.auth.backends.ModelBackend",
    "baseapp_auth.permissions.UsersPermissionsBackend",
    *plugin_registry.get("AUTHENTICATION_BACKENDS", "baseapp_pages"),
    *plugin_registry.get("AUTHENTICATION_BACKENDS", "baseapp_profiles"),
    *plugin_registry.get("AUTHENTICATION_BACKENDS", "baseapp_comments"),
    *plugin_registry.get("AUTHENTICATION_BACKENDS", "baseapp.activity_log"),
    *plugin_registry.get("AUTHENTICATION_BACKENDS", "baseapp_reactions"),
    *plugin_registry.get("AUTHENTICATION_BACKENDS", "baseapp_reports"),
    *plugin_registry.get("AUTHENTICATION_BACKENDS", "baseapp_ratings"),
    *plugin_registry.get("AUTHENTICATION_BACKENDS", "baseapp_follows"),
    *plugin_registry.get("AUTHENTICATION_BACKENDS", "baseapp_blocks"),
    *plugin_registry.get("AUTHENTICATION_BACKENDS", "baseapp_chats"),
    *plugin_registry.get("AUTHENTICATION_BACKENDS", "baseapp_organizations"),
    *plugin_registry.get("AUTHENTICATION_BACKENDS", "baseapp_files"),
    *plugin_registry.get("AUTHENTICATION_BACKENDS", "baseapp_payments"),
]

ADMIN_TIME_ZONE = "UTC"

# URL Shortening
URL_SHORTENING_PREFIX = "c"

# Wagtail
WAGTAIL_SITE_NAME = "Test Project"

# Constance
CONSTANCE_BACKEND = "constance.backends.memory.MemoryBackend"
CONSTANCE_CONFIG = OrderedDict(
    [
        (
            "USER_PASSWORD_EXPIRATION_INTERVAL",
            (
                365 * 2,
                "The time interval (in days) after which a user will need to reset their password.",
            ),
        ),
        (
            "BLOCKLISTED_WORDS",
            ("", "Comma-separated list of blocked words for user generated content."),
        ),
        (
            "EMAIL_VERIFICATION_REQUIRED",
            (False, "Require email verification for new users."),
        ),
        (
            "STRIPE_CUSTOMER_ENTITY_MODEL",
            (
                "profiles.Profile",
                "The model used to link the Stripe customer entity. It must have an target field that point to an entity with an email field, or have an email field itself.",
            ),
        ),
        (
            "ANONYMIZE_TASK_DELAY_DAYS",
            (19, "Delay in days before running anonymize user task"),
        ),
        (
            "SEND_USER_ANONYMIZE_EMAIL_TO_SUPERUSERS",
            (False, "Whether to send anonymize/delete user notification emails to superusers"),
        ),
    ]
    + plugin_registry.get_all_constance_config(),
)

# Stripe
STRIPE_SECRET_KEY = env("STRIPE_SECRET_KEY")
STRIPE_WEBHOOK_SECRET = env("STRIPE_WEBHOOK_SECRET")

# Profiles
BASEAPP_PROFILES_PROFILE_MODEL = "profiles.Profile"
BASEAPP_PROFILES_PROFILEUSERROLE_MODEL = "profiles.ProfileUserRole"

# Reactions
BASEAPP_REACTIONS_REACTION_MODEL = "reactions.Reaction"
BASEAPP_REACTIONS_REACTABLEMETADATA_MODEL = "reactions.ReactableMetadata"
BASEAPP_REACTIONS_ENABLE_NOTIFICATIONS = False

# Comments
BASEAPP_COMMENTS_COMMENT_MODEL = "comments.Comment"
BASEAPP_COMMENTS_COMMENTABLEMETADATA_MODEL = "comments.CommentableMetadata"

# Content Feed
BASEAPP_CONTENT_FEED_CONTENTPOST_MODEL = "content_feed.ContentPost"
BASEAPP_CONTENT_FEED_CONTENTPOSTIMAGE_MODEL = "content_feed.ContentPostImage"

# Follows
BASEAPP_FOLLOWS_FOLLOW_MODEL = "follows.Follow"
BASEAPP_FOLLOWS_FOLLOWABLEMETADATA_MODEL = "follows.FollowableMetadata"

# Impersonation
BASEAPP_IMPERSONATION_IMPERSONATIONSESSION_MODEL = "impersonation.ImpersonationSession"
BASEAPP_IMPERSONATION_IMPERSONATIONACTION_MODEL = "impersonation.ImpersonationAction"

# Blocks
BASEAPP_BLOCKS_BLOCK_MODEL = "blocks.Block"
BASEAPP_BLOCKS_BLOCKABLEMETADATA_MODEL = "blocks.BlockableMetadata"

# Ratings
BASEAPP_RATINGS_RATE_MODEL = "ratings.Rate"
BASEAPP_RATINGS_RATABLEMETADATA_MODEL = "ratings.RatableMetadata"

# Reports
BASEAPP_REPORTS_REPORT_MODEL = "reports.Report"
BASEAPP_REPORTS_REPORTTYPE_MODEL = "reports.ReportType"
BASEAPP_REPORTS_REPORTABLEMETADATA_MODEL = "reports.ReportableMetadata"

# Pages
BASEAPP_PAGES_PAGE_MODEL = "pages.Page"

# Organizations
BASEAPP_ORGANIZATIONS_ORGANIZATION_MODEL = "organizations.Organization"

# Chats
BASEAPP_CHATS_CHATROOM_MODEL = "social_chats.ChatRoom"
BASEAPP_CHATS_CHATROOMPARTICIPANT_MODEL = "social_chats.ChatRoomParticipant"
BASEAPP_CHATS_UNREADMESSAGECOUNT_MODEL = "social_chats.UnreadMessageCount"
BASEAPP_CHATS_MESSAGE_MODEL = "social_chats.Message"
BASEAPP_CHATS_MESSAGESTATUS_MODEL = "social_chats.MessageStatus"

# Files
BASEAPP_FILES_FILE_MODEL = "files.File"
BASEAPP_FILES_FILETARGET_MODEL = "files.FileTarget"

# Notifications
NOTIFICATIONS_NOTIFICATION_MODEL = "notifications.Notification"
BASEAPP_NOTIFICATIONS_NOTIFICATIONSETTING_MODEL = "notifications.NotificationSetting"

# Payments
BASEAPP_PAYMENTS_CUSTOMER_MODEL = "payments.Customer"
BASEAPP_PAYMENTS_SUBSCRIPTION_MODEL = "payments.Subscription"
BASEAPP_PAYMENTS_PURCHASE_MODEL = "payments.Purchase"
BASEAPP_PAYMENTS_PURCHASELINE_MODEL = "payments.PurchaseLine"
BASEAPP_PAYMENTS_CARDHOLD_MODEL = "payments.CardHold"
BASEAPP_PAYMENTS_CARD_HOLD_TARGETS = {
    "testapp.HoldableOrder": "testproject.testapp.card_holds.HoldableOrderHoldTarget",
}
BASEAPP_PAYMENTS_CARD_HOLD_KEY_PREFIX = "testproject"
# pytest-django's `db` wraps every test in a transaction; the guard is tested with it on.
BASEAPP_PAYMENTS_CARD_HOLD_REQUIRE_AUTOCOMMIT = False

# Referrals
BASEAPP_REFERRALS_USERREFERRAL_MODEL = "referrals.UserReferral"

# Mentions
BASEAPP_MENTIONS_MENTION_MODEL = "social_mentions.Mention"

# Graphene query optimizer
GRAPHQL_QUERY_OPTIMIZER = {
    "ALLOW_CONNECTION_AS_DEFAULT_NESTED_TO_MANY_FIELD": True,
}

# Social auth
SOCIAL_AUTH_PIPELINE_MODULE = "baseapp_social_auth.tests.pipeline"
SOCIAL_AUTH_FACEBOOK_KEY = "1234"
SOCIAL_AUTH_FACEBOOK_SECRET = "abcd"
SOCIAL_AUTH_TWITTER_KEY = "1234"
SOCIAL_AUTH_TWITTER_SECRET = "1234"
SOCIAL_AUTH_LINKEDIN_OAUTH2_KEY = "1234"
SOCIAL_AUTH_LINKEDIN_OAUTH2_SECRET = "1234"
SOCIAL_AUTH_GOOGLE_OAUTH2_KEY = "1234"
SOCIAL_AUTH_GOOGLE_OAUTH2_SECRET = "1234"
SOCIAL_AUTH_PIPELINE = [
    "social_core.pipeline.social_auth.social_details",
    "social_core.pipeline.social_auth.social_uid",
    "social_core.pipeline.social_auth.auth_allowed",
    "social_core.pipeline.social_auth.social_user",
    "baseapp_social_auth.cache.pipeline.cache_access_token",
    "baseapp_social_auth.tests.pipeline.get_username",
    "social_core.pipeline.user.create_user",
    "social_core.pipeline.social_auth.associate_user",
    "social_core.pipeline.social_auth.load_extra_data",
    "social_core.pipeline.user.user_details",
    "baseapp_social_auth.tests.pipeline.set_avatar",
    "baseapp_social_auth.tests.pipeline.set_is_new",
    "baseapp_social_auth.tests.pipeline.link_user_to_referrer",
]
from baseapp_social_auth.settings import (  # noqa
    SOCIAL_AUTH_BEAT_SCHEDULES,
    SOCIAL_AUTH_FACEBOOK_PROFILE_EXTRA_PARAMS,
    SOCIAL_AUTH_FACEBOOK_SCOPE,
    SOCIAL_AUTH_GOOGLE_OAUTH2_AUTH_EXTRA_ARGUMENTS,
    SOCIAL_AUTH_GOOGLE_OAUTH2_SCOPE,
    SOCIAL_AUTH_LINKEDIN_OAUTH2_FIELD_SELECTORS,
    SOCIAL_AUTH_LINKEDIN_OAUTH2_SCOPE,
    SOCIAL_AUTH_USER_FIELDS,
)

if SOCIAL_AUTH_FACEBOOK_KEY and SOCIAL_AUTH_FACEBOOK_SECRET:
    AUTHENTICATION_BACKENDS.append("social_core.backends.facebook.FacebookOAuth2")
if SOCIAL_AUTH_TWITTER_KEY and SOCIAL_AUTH_TWITTER_SECRET:
    AUTHENTICATION_BACKENDS.append("social_core.backends.twitter.TwitterOAuth")
if SOCIAL_AUTH_LINKEDIN_OAUTH2_KEY and SOCIAL_AUTH_LINKEDIN_OAUTH2_SECRET:
    AUTHENTICATION_BACKENDS.append("social_core.backends.linkedin.LinkedinOAuth2")
if SOCIAL_AUTH_GOOGLE_OAUTH2_KEY and SOCIAL_AUTH_GOOGLE_OAUTH2_SECRET:
    AUTHENTICATION_BACKENDS.append("social_core.backends.google.GoogleOAuth2")

# JWT Authentication
SIMPLE_JWT = {
    # It will work instead of the default serializer(TokenObtainPairSerializer).
    "TOKEN_OBTAIN_SERIALIZER": "testproject.users.rest_framework.jwt.serializers.MyTokenObtainPairSerializer",
    "TOKEN_REFRESH_SERIALIZER": "baseapp_auth.impersonation.serializers.ImpersonationJwtRefreshSerializer",
    # ...
}
JWT_CLAIM_SERIALIZER_CLASS = "baseapp_auth.rest_framework.users.serializers.UserBaseSerializer"

# Swagger docs (drf-spectacular)
PUBLISH_SWAGGER_DOC = env("PUBLISH_SWAGGER_DOC", default=True, required=False)

if PUBLISH_SWAGGER_DOC:
    INSTALLED_APPS += ["drf_spectacular"]
    REST_FRAMEWORK["DEFAULT_SCHEMA_CLASS"] = "drf_spectacular.openapi.AutoSchema"

# Sites
FRONT_CONFIRM_EMAIL_URL = FRONT_URL + "/confirm-email/{id}/{token}"
FRONT_FORGOT_PASSWORD_URL = FRONT_URL + "/forgot-password/{token}"
FRONT_CHANGE_EMAIL_CONFIRM_URL = FRONT_URL + "/change-email/{id}/{token}"
FRONT_CHANGE_EMAIL_VERIFY_URL = FRONT_URL + "/change-email-verify/{id}/{token}"
FRONT_CHANGE_EXPIRED_PASSWORD_URL = FRONT_URL + "/change-expired-password/{token}"
FRONT_ACCEPT_INVITATION_URL = FRONT_URL + "/accept-invitation/{token}"

# IOS Deep Links
IOS_CONFIRM_EMAIL_DEEP_LINK = False
IOS_FORGOT_PASSWORD_DEEP_LINK = False
IOS_CHANGE_EMAIL_DEEP_LINK = False
IOS_ACCEPT_INVITATION_DEEP_LINK = False

# Android Deep Links
ANDROID_CONFIRM_EMAIL_DEEP_LINK = False
ANDROID_FORGOT_PASSWORD_DEEP_LINK = False
ANDROID_CHANGE_EMAIL_DEEP_LINK = False
ANDROID_ACCEPT_INVITATION_DEEP_LINK = False

# Phone Numbers
PHONENUMBER_DB_FORMAT = "E164"

# BRANCH.IO
BRANCHIO_KEY = env("BRANCHIO_KEY", "N/A")

# AUTOFIELD
DEFAULT_AUTO_FIELD = "django.db.models.AutoField"

# Register the extra settings from the BaseApp apps
plugin_settings = plugin_registry.get_all_django_extra_settings()
for key, value in plugin_settings.items():
    if key not in globals():
        globals()[key] = value

# Anything after this line will override the plugin settings, so you can customize them.

E2E = {
    "ENABLED": True,
    "SCRIPTS_PACKAGE": "testproject.e2e.scripts",
}

# Comments
BASEAPP_COMMENTS_ENABLE_NOTIFICATIONS = False

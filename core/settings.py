import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

# Add apps/ to Python path so we can import apps.core, apps.accounts, etc.
sys.path.insert(0, str(BASE_DIR / "apps"))

# Read KEY=value lines from a `.env` file next to manage.py (git-ignored). Real environment variables win.
_env = BASE_DIR / ".env"
if _env.is_file():
    for _line in _env.read_text().splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _v = _line.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip().strip("\"'"))

SECRET_KEY = os.environ.get(
    "DJANGO_SECRET_KEY",
    "django-insecure-!n(6jx1*y%1%3p+lz^jcw3)%m2$v-st6rrry@ipec8pc)i)@p7",
)

DEBUG = os.environ.get("DJANGO_DEBUG", "True").lower() in ("true", "1", "yes")

# Outside DEBUG the built-in development keys must not be used: the SECRET_KEY
# signs sessions and the Fernet key protects shared-server passwords, and both
# defaults are public in the repository.
if not DEBUG:
    from django.core.exceptions import ImproperlyConfigured

    for _name in ("DJANGO_SECRET_KEY", "SHARED_SERVER_ENCRYPTION_KEY"):
        if not os.environ.get(_name):
            raise ImproperlyConfigured(f"{_name} must be set when DJANGO_DEBUG is off.")

ALLOWED_HOSTS = os.environ.get("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")

INSTALLED_APPS = [
    # First, so `manage.py runserver` is daphne's ASGI server and serves the
    # WebSocket routes (/ws/presence/, /ws/inbox/) as well as HTTP. Without it
    # runserver is plain WSGI and every WebSocket gets a 404.
    "daphne",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.sites",
    "rest_framework",
    "django_htmx",
    "corsheaders",
    "channels",
    "allauth",
    "allauth.account",
    "allauth.socialaccount",
    "apps.core",
    "apps.accounts",
    "apps.products",
    "apps.ingestion",
    "apps.errors",
    "apps.tickets",
    "apps.automation",
    "apps.feedback",
    "apps.leads",
    "apps.dashboards",
    "apps.dsr",
    "apps.attendance",
    "apps.reminders",
    "apps.leave",
    "apps.expenses",
    "apps.costing",
    "apps.payroll",
    "apps.serop",
    "apps.presence",
    "apps.notifications",
    "apps.reports",
    "apps.appauth",
    "apps.licensing",
    "drf_spectacular",  # OpenAPI schema for the web API
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    # Compress responses (pages were ~340 KB uncompressed). Right after Security so it wraps the rest.
    "django.middleware.gzip.GZipMiddleware",
    "apps.core.middleware.ServerTimingMiddleware",
    "apps.webapi.errors.JsonServerErrorMiddleware",  # a crash under /api/web/ answers JSON
    "corsheaders.middleware.CorsMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "allauth.account.middleware.AccountMiddleware",
    "apps.core.middleware.CurrentCompanyMiddleware",
    "django_htmx.middleware.HtmxMiddleware",
]

ROOT_URLCONF = "core.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "core.wsgi.application"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "db.sqlite3",
        # One writer at a time, so make them queue. A deferred transaction that reads and
        # then writes (every `punch`, `get_or_create`, presence beat) fails at once with
        # "database is locked" when another writer got in between, whatever the timeout;
        # IMMEDIATE takes the write lock up front and the timeout then really waits.
        # Not WAL: the compose file mounts only db.sqlite3, and `cp db.sqlite3` backups
        # would miss the -wal file.
        "OPTIONS": {"transaction_mode": "IMMEDIATE", "timeout": 20},
    }
}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
# Asia/Kolkata, not UTC. `WorkShift.start_time` is 10:00 and every lateness
# band, every `date:"g:i A"` in a template and every cycle boundary is read in
# this zone, so a UTC default silently shifted the whole company four and a half
# hours: a 10:00 IST arrival punched at 10:00 was stored as 04:30 local and read
# as five and a half hours early, and nobody was ever late. Storage is still
# UTC (`USE_TZ`); only display and all day-boundary arithmetic change.
TIME_ZONE = "Asia/Kolkata"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"

MEDIA_URL = "media/"
MEDIA_ROOT = BASE_DIR / "media"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Shown in the sidebar footer and served by /api/v1/version/. There are no git
# tags in this repo, so `git describe` yields only a commit hash, which is not
# something to show a user. Bump this when cutting a release, and start a new
# "## [Unreleased]" block in CHANGELOG.md above the one you just closed.
APP_VERSION = os.environ.get("DJANGO_APP_VERSION", "2.4.0")
# Where the CRM now lives. Old website addresses on this server show a "moved" page that points here.
NEW_APP_URL = os.environ.get("NEW_APP_URL", "https://crm.beforthtech.com")
# CardSnap cloud backup: days erased cards wait before purge_cardsnap_cards removes them; the consent text version
# the app must have shown; days the staff-access log is kept.
CARDSNAP_RETENTION_DAYS = int(os.environ.get("CARDSNAP_RETENTION_DAYS", "30"))
CARDSNAP_CONSENT_VERSION = 1
CARDSNAP_AUTO_PURGE = os.environ.get("CARDSNAP_AUTO_PURGE", "1") != "0"  # the server erases due CardSnap data itself
SCAN_FEEDBACK_RETENTION_DAYS = int(os.environ.get("SCAN_FEEDBACK_RETENTION_DAYS", "400"))
CARDSNAP_AUDIT_RETENTION_DAYS = int(os.environ.get("CARDSNAP_AUDIT_RETENTION_DAYS", "365"))
CHANGELOG_PATH = BASE_DIR / "CHANGELOG.md"

# Auth
AUTH_USER_MODEL = "accounts.User"
LOGIN_URL = "/login/"
LOGIN_REDIRECT_URL = "dashboards:index"  # a URL *name*: the path is in core/urls.py
LOGOUT_REDIRECT_URL = "/login/"

# The active workspace is stored in the session under this key.
ACTIVE_COMPANY_SESSION_KEY = "active_company_id"

# How long an OAuth bearer token (Serop, DSR MCP) works before the person signs in again.
EXTERNAL_TOKEN_LIFETIME_DAYS = 30
# A DSR entry's single-entry cap, and how far past the punch card a day's non-manual entries may run.
DSR_MAX_ENTRY_HOURS = 12
DSR_ATTENDANCE_TOLERANCE_MINUTES = 30

# django-allauth
SITE_ID = 1
ACCOUNT_LOGIN_METHODS = {"email"}
ACCOUNT_SIGNUP_FIELDS = ["email*", "username*", "password1*", "password2*"]
ACCOUNT_EMAIL_VERIFICATION = "none"
ACCOUNT_ADAPTER = "allauth.account.adapter.DefaultAccountAdapter"
ACCOUNT_SIGNUP_REDIRECT_URL = "/login/"

# Login / logout routes handled by our own views, not allauth's defaults
ACCOUNT_LOGIN_BY_CODE_ENABLED = False
ACCOUNT_LOGIN_BY_PASSWORD_ENABLED = True

# Django REST Framework
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [],
    "DEFAULT_PERMISSION_CLASSES": [],
    # Ingestion views set their own per-key throttle (apps.ingestion.views).
    "DEFAULT_THROTTLE_CLASSES": [],
    "DEFAULT_THROTTLE_RATES": {
        "apikey": "600/minute",
    },
    "UNAUTHENTICATED_USER": None,
    # Only used to build the schema; it changes nothing about how any API behaves.
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
}

# The OpenAPI schema covers only the web API (the React app's contract).
SPECTACULAR_SETTINGS = {
    "TITLE": "Web API",
    "DESCRIPTION": "Session cookie + CSRF. Errors are {code, message, fields?}.",
    "VERSION": "1",
    "SERVE_INCLUDE_SCHEMA": False,
    "PREPROCESSING_HOOKS": ["apps.webapi.schema.only_web_api"],
    # Several things are called "status" and "type"; each set of choices needs its own name. The ticket ones keep theirs.
    "ENUM_NAME_OVERRIDES": {
        "StatusEnum": "apps.tickets.models.Ticket.Status",
        "TypeEnum": "apps.tickets.models.Ticket.TicketType",
        "ErrorStatusEnum": "apps.ingestion.models.ErrorGroup.STATUS_CHOICES",
        "TargetTypeEnum": ["ticket", "error"],
        "LeadStatusEnum": "apps.leads.models.Lead.Status",
        "SurveyStatusEnum": "apps.feedback.models.Survey.Status",
        "LeaveStatusEnum": "apps.leave.models.LeaveRequest.Status",
        "ProjectStageEnum": "apps.products.lifecycle.STAGES",
    },
}

# TLS ends at the reverse proxy in front of the container. Set this to 1 there so
# Django trusts X-Forwarded-Proto and builds https:// links (the website-lead webhook
# URL is built this way). Leave it off if the app is reachable without the proxy,
# because anyone could then fake the header.
if os.environ.get("DJANGO_BEHIND_HTTPS_PROXY", "").lower() in ("1", "true", "yes"):
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# CSRF
# Same page as Django's default, except under /api/web/ where the failure is JSON.
CSRF_FAILURE_VIEW = "apps.webapi.errors.csrf_failure"
CSRF_TRUSTED_ORIGINS = os.environ.get(
    "CSRF_TRUSTED_ORIGINS",
    "https://crm.beforth.in,http://localhost:8011,http://127.0.0.1:8011",
).split(",")

# CORS — scoped to the Serop desktop app's bearer-token API and the public website-lead webhook.
# These paths carry no cookies, so allowing any origin on them is safe; the
# rest of the CRM (session-cookie web UI) is untouched by corsheaders.
CORS_URLS_REGEX = r"^/(oauth|api/serop|api/v1/leads)/.*$"
CORS_ALLOW_ALL_ORIGINS = True
CORS_ALLOW_CREDENTIALS = False

# Serop desktop app integration
ASGI_APPLICATION = "core.asgi.application"
REDIS_URL = os.environ.get("REDIS_URL")
if REDIS_URL:
    CHANNEL_LAYERS = {
        "default": {
            "BACKEND": "channels_redis.core.RedisChannelLayer",
            # channels_redis blocks on a 5 s BZPOPMIN; redis-py 8 also times a read out at 5 s,
            # so an idle socket crashed with 1011. Keep the client timeout above the block time.
            "CONFIG": {"hosts": [{"address": REDIS_URL, "socket_timeout": 30}]},
        },
    }
else:
    # No Redis configured (a plain `runserver`): live updates still work inside
    # this one process. Set REDIS_URL when running more than one worker.
    CHANNEL_LAYERS = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}

# Web push (notifications when the app is closed). Generate a key pair with
#   python -c "from py_vapid import Vapid; v=Vapid(); v.generate_keys(); print(v.private_pem().decode()); print(v.public_key)"
# or `npx web-push generate-vapid-keys`. With no private key the feature is off
# and the bell still works.
WEBPUSH_VAPID_PUBLIC_KEY = os.environ.get("WEBPUSH_VAPID_PUBLIC_KEY", "")
WEBPUSH_VAPID_PRIVATE_KEY = os.environ.get("WEBPUSH_VAPID_PRIVATE_KEY", "")
WEBPUSH_VAPID_SUBJECT = os.environ.get("WEBPUSH_VAPID_SUBJECT", "mailto:admin@example.com")

# Fernet key used to encrypt shared-server passwords (apps.serop.models.SeropSharedServer).
# Generate one with:
#   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# The company whose owners and admins may open what belongs to the whole install: CardSnap users and cards, scan
# quality and email settings. Unset: superusers, plus the owners and admins while there is only one company.
PLATFORM_COMPANY_ID = os.environ.get("PLATFORM_COMPANY_ID", "").strip()

SHARED_SERVER_ENCRYPTION_KEY = os.environ.get(
    "SHARED_SERVER_ENCRYPTION_KEY",
    "Wj9_TxFEXHDzzcaYIxY3dfCjyK2_9pZDesWRfpFIcWA=",
)

# CardSnap mobile-app auth (apps.appauth). The JWT secret signs 15-minute access tokens; share it with the
# Marketing API (or any verifier) so it can accept them. Outside DEBUG it must be set explicitly.
APPAUTH_JWT_SECRET = os.environ.get("JWT_SECRET") or ("" if not DEBUG else "dev-only-appauth-jwt-secret-change-me-0123456789")
if not APPAUTH_JWT_SECRET:
    from django.core.exceptions import ImproperlyConfigured

    raise ImproperlyConfigured("JWT_SECRET must be set when DJANGO_DEBUG is off.")
# Accepted Google OAuth client IDs (the ID token's `aud`): web first, then optional Android / iOS.
GOOGLE_CLIENT_IDS = [c.strip() for c in (os.environ.get("GOOGLE_WEB_CLIENT_ID", "") + "," + os.environ.get(
    "GOOGLE_ANDROID_CLIENT_ID", "") + "," + os.environ.get("GOOGLE_IOS_CLIENT_ID", "")).split(",") if c.strip()]
# Sign in with Apple: the app bundle ID(s) (the identity token's `aud`), comma separated.
APPLE_CLIENT_IDS = [c.strip() for c in os.environ.get("APPLE_CLIENT_ID", "").split(",") if c.strip()]
# Optional deep link the reset email appends ?token=... to, e.g. cardsnap://reset-password
APPAUTH_RESET_URL = os.environ.get("APPAUTH_RESET_URL", "")

# Outgoing mail goes through the Mailflare API (apps/appauth/mailflare_backend.py), never SMTP. An admin enters the
# key under Email settings (stored encrypted); MAILFLARE_API_URL / _API_KEY / _MAILBOX_ID / _FROM_ADDRESS are the fallback.
EMAIL_BACKEND = "apps.appauth.mailflare_backend.MailflareEmailBackend"
DEFAULT_FROM_EMAIL = os.environ.get("DEFAULT_FROM_EMAIL", "CardSnap <no-reply@localhost>")

"""
Base Django settings shared by every environment.

Do NOT use this module directly as DJANGO_SETTINGS_MODULE. Point at one of the
environment modules instead, which import everything here and then override the
bits that differ:

    config.settings.dev   – local development (DEBUG on, SQLite, console email)
    config.settings.prod  – production (DEBUG off, secrets from env, hardened)

manage.py and the test runner default to `dev`; wsgi/asgi default to `prod`.
"""

from pathlib import Path

from dotenv import load_dotenv

# Build paths inside the project like this: BASE_DIR / 'subdir'.
# base.py lives at backend/config/settings/base.py, so three parents up is the
# backend/ project root (where manage.py, db.sqlite3 and .env live).
BASE_DIR = Path(__file__).resolve().parent.parent.parent

# Load secrets (Paystack keys, etc.) from a local .env file if present.
load_dotenv(BASE_DIR / '.env')


# Application definition

INSTALLED_APPS = [
    # Replaces 'django.contrib.admin' to install the CooperativeOS admin site,
    # which restricts entry to platform admins (see core/admin_site.py).
    'core.admin_config.CooperativeOSAdminConfig',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',

    # Third-party
    'rest_framework',
    'rest_framework.authtoken',
    'corsheaders',

    # CooperativeOS apps
    'core',
    'tenants',
    'accounts',
    'ledger',
    'contributions',
    'payments',
    'audit',
    'governance',
    'communications',
    'reports',
    'platform_admin',
    'savings',
    'dividends',
    'loans',
    'approvals',
    'referrals',
    'risk',
]

MIDDLEWARE = [
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',

    # Resolves the active tenant (cooperative) for the request and binds it
    # to a thread-local so tenant-scoped querysets filter automatically.
    'core.middleware.CurrentTenantMiddleware',
]

# Custom user (phone/email login, NDPA-relevant PII fields).
AUTH_USER_MODEL = 'accounts.User'
# Sign in with the account's email or its phone number (accounts.identity).
AUTHENTICATION_BACKENDS = ['accounts.identity.EmailOrPhoneBackend']

# --- Django REST Framework -------------------------------------------------
REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'rest_framework.authentication.TokenAuthentication',
        'rest_framework.authentication.SessionAuthentication',
    ],
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.IsAuthenticated',
    ],
    'DEFAULT_PAGINATION_CLASS': 'core.pagination.StandardPagination',
    'PAGE_SIZE': 25,
    # Logs every API failure before returning DRF's normal response. Without
    # this, 4xx responses never reach any logger (see core/exception_handler).
    'EXCEPTION_HANDLER': 'core.exception_handler.logging_exception_handler',
    # Applied per-view via ScopedRateThrottle, not globally. Password reset is
    # unauthenticated and emails a third party, so it is abusable on two counts.
    'DEFAULT_THROTTLE_RATES': {
        'password_reset': '5/hour',
        # Using an access code. A secretary may set several members up from
        # one phone in an afternoon; each code is also burnt after five wrong
        # tries (accounts.access_codes).
        'access_code': '20/hour',
        # Changing your own password needs the current one, so this caps how
        # fast a stolen session can guess at it.
        'password_change': '10/hour',
        # Public signup writes rows and sends mail on behalf of a stranger.
        'signup': '10/hour',
        # Login is the one endpoint that accepts guessed passwords. The scope
        # counts successful sign-ins too, so the rate is sized for a whole
        # cooperative office behind a single NAT address arriving at 9am —
        # tight enough to stop automated stuffing, which runs orders of
        # magnitude faster than any human queue.
        'login': '30/min',
        # The public invoice-pay link. Unauthenticated by necessity — an
        # officer opens it from their inbox — so it is rate limited to make
        # guessing at pay tokens pointless as well as improbable.
        'invoice_pay': '20/hour',
    },
}

# HTTP header the client sends to select the active cooperative (tenant).
TENANT_HEADER = 'HTTP_X_COOPERATIVE_ID'

# Platform-wide default currency (Naira). Individual coops may override.
DEFAULT_CURRENCY = 'NGN'

# --- Payment Service Providers --------------------------------------------
# Secrets used to verify inbound webhook signatures. Real values come from the
# environment in staging/production; never commit live keys.
import os  # noqa: E402



def _key(name, default=''):
    """A provider key from the environment, with stray wrapping removed.

    A trailing space, a Windows line ending or quotes pasted around the value
    (all easy to introduce through cPanel's environment editor or a hand-edited
    .env) are sent verbatim in the Authorization header, and Paystack answers
    401 Unauthorized — which looks exactly like a wrong key.
    """
    return os.environ.get(name, default).strip().strip('"').strip("'").strip()


PAYSTACK_SECRET_KEY = _key('PAYSTACK_SECRET_KEY', 'sk_test_dev')
PAYSTACK_PUBLIC_KEY = _key('PAYSTACK_PUBLIC_KEY')
PAYSTACK_BASE_URL = os.environ.get('PAYSTACK_BASE_URL', 'https://api.paystack.co')
# Where Paystack returns the payer after checkout (the webhook remains a backup
# source of truth). Empty → Paystack uses the dashboard default.
PAYSTACK_CALLBACK_URL = os.environ.get('PAYSTACK_CALLBACK_URL', '')
# Split settlement to each coop's own subaccount. Off by default so you can test
# with just a key; turn on once real subaccount codes are stored on ProviderAccount.
PAYSTACK_USE_SUBACCOUNT = (
    os.environ.get('PAYSTACK_USE_SUBACCOUNT', 'false').lower() == 'true'
)
# The percentage_charge set on each cooperative's Paystack subaccount.
#
# Deliberately 0, and deliberately configurable rather than hard-coded. Paystack
# documents this field as the split percentage on a subaccount, but which side
# of the split it names — the main account's cut or the subaccount's share — is
# not stated unambiguously enough to encode as money maths here. At 0 the
# reading does not matter: no split charge is applied either way, and the
# society receives its settlement net only of Paystack's own transaction fees.
#
# Platform revenue comes from subscriptions (see Plan/Subscription/Invoice), not
# from a cut of members' contributions. Confirm the semantics against Paystack's
# current documentation before setting this to anything else.
# Paystack's processing fee, passed to the member on loan repayments so the
# society receives the whole repayment (payments/fees.py). Defaults are
# Paystack's published local card pricing; override if Paystack changes it.
PAYSTACK_FEE_PERCENT = os.environ.get('PAYSTACK_FEE_PERCENT', '1.5')
PAYSTACK_FEE_FLAT = os.environ.get('PAYSTACK_FEE_FLAT', '100')
PAYSTACK_FEE_FLAT_WAIVED_BELOW = os.environ.get(
    'PAYSTACK_FEE_FLAT_WAIVED_BELOW', '2500')
PAYSTACK_FEE_CAP = os.environ.get('PAYSTACK_FEE_CAP', '2000')

PAYSTACK_SUBACCOUNT_PERCENTAGE = float(
    os.environ.get('PAYSTACK_SUBACCOUNT_PERCENTAGE', '0')
)
FLUTTERWAVE_SECRET_HASH = os.environ.get(
    'FLUTTERWAVE_SECRET_HASH', 'flw_test_hash',
)

# --- Subscription billing ---------------------------------------------------
# A cooperative operates free for its first month after going live, is then
# invoiced monthly, and is reminded every few days until it pays. These are
# settings rather than literals because they are commercial policy, not
# mechanics — expect them to be argued about and changed.
# Free period granted at go-live, before the first invoice is raised.
BILLING_TRIAL_DAYS = int(os.environ.get('BILLING_TRIAL_DAYS', '30'))
# How long a cooperative has to settle an invoice before it counts as overdue.
BILLING_DUE_DAYS = int(os.environ.get('BILLING_DUE_DAYS', '7'))
# Gap between payment reminders once an invoice is outstanding.
BILLING_REMINDER_INTERVAL_DAYS = int(
    os.environ.get('BILLING_REMINDER_INTERVAL_DAYS', '3'))
# Days past the due date before a cooperative is suspended. Deliberately long:
# suspending locks real members out of their own savings records, so it is a
# last resort after roughly ten reminders, not a first response.
BILLING_SUSPEND_AFTER_DAYS = int(
    os.environ.get('BILLING_SUSPEND_AFTER_DAYS', '30'))

# --- White-label -----------------------------------------------------------
# CNAME target cooperatives point their custom domains at.
# Cooperatives point their own domain's CNAME at this host, so it must be one
# we actually control AND one that resolves: changing this line does not create
# the DNS record. `tenants.mycooperativeos.com` needs an A record (or CNAME) of
# its own aimed at this server before any white-label domain can go live.
WHITE_LABEL_CNAME_TARGET = os.environ.get(
    'WHITE_LABEL_CNAME_TARGET', 'tenants.mycooperativeos.com',
)

# --- Messaging -------------------------------------------------------------
# The email *backend* is chosen per environment (console in dev, SMTP in prod).
# Must be an address the relay has verified: Brevo (and every other relay)
# accepts a message and only then checks whether you may send as this address,
# so an unverified sender fails silently — see core.checks.core.W004.
DEFAULT_FROM_EMAIL = os.environ.get(
    'DEFAULT_FROM_EMAIL', 'CooperativeOS <info@mycooperativeos.com>',
)

# Absolute base for links inside emails. Email clients have no notion of the
# request, so a relative password-reset link is worthless — this must be set to
# the public origin in production.
SITE_URL = os.environ.get('SITE_URL', 'http://localhost:5173')

# Paystack will not open a checkout without an email. Members who have none
# pay as member-<id>@ this domain, which receives no mail
# (accounts.identity.payer_email).
PAYER_EMAIL_DOMAIN = os.environ.get('PAYER_EMAIL_DOMAIN',
                                    'members.mycooperativeos.com')

# --- SMS -------------------------------------------------------------------
# Access codes by text message (communications.sms). With no Termii key SMS is
# off, and members with no email get their codes from an officer instead.
TERMII_API_KEY = os.environ.get('TERMII_API_KEY', '')
# Must be approved by Termii for this account.
TERMII_SENDER_ID = os.environ.get('TERMII_SENDER_ID', '')
# Shown on the Termii dashboard; it differs between accounts.
TERMII_BASE_URL = os.environ.get('TERMII_BASE_URL', 'https://api.ng.termii.com')
TERMII_CHANNEL = os.environ.get('TERMII_CHANNEL', 'dnd')
SMS_BACKEND = os.environ.get('SMS_BACKEND', 'termii' if TERMII_API_KEY else '')
# Calling codes texts may go to; anything else is refused before it costs.
SMS_ALLOWED_COUNTRY_CODES = [
    code.strip().lstrip('+') for code in
    os.environ.get('SMS_ALLOWED_COUNTRY_CODES', '234').split(',')
    if code.strip()
]
# All texts in any 24 hours, a ceiling on the bill.
SMS_DAILY_LIMIT = int(os.environ.get('SMS_DAILY_LIMIT', '300'))

ROOT_URLCONF = 'config.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        # Project templates win over app templates — needed to override
        # admin/base_site.html, since the admin app is listed first and
        # APP_DIRS would otherwise find its copy before ours.
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'


# Password validation
# https://docs.djangoproject.com/en/5.2/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]


# Internationalization
# https://docs.djangoproject.com/en/5.2/topics/i18n/

LANGUAGE_CODE = 'en-us'

TIME_ZONE = 'UTC'

USE_I18N = True

USE_TZ = True


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/5.2/howto/static-files/

STATIC_URL = 'static/'

# Uploaded media (member photos, KYC documents). Local filesystem in dev;
# swap DEFAULT_FILE_STORAGE for S3/GCS in production.
MEDIA_URL = 'media/'
MEDIA_ROOT = BASE_DIR / 'media'

# Media prefixes that must NOT be publicly readable. Everything else under
# /media/ stays open, because it is meant to be: cooperative logos and
# favicons, platform branding, site-content photographs and the uploaded APK
# all appear on the marketing site to anonymous visitors.
#
# The first two hold NDPA-regulated personal data — a member's photograph and
# their KYC documents (means of ID, proof of address, membership form); the
# third, a society's own KYC papers. All are served only through a signed,
# expiring URL minted by core.media, or to a staff admin session. See
# core/media.py for the design and its trade-off.
PRIVATE_MEDIA_PREFIXES = ('member_photos/', 'member_documents/',
                          'coop_documents/')

# How long a signed media URL stays valid. Long enough that a page left open or
# a document opened in a new tab still works; short enough that a forwarded
# link stops resolving. The URL is the authorisation for this window.
PRIVATE_MEDIA_TTL = int(os.environ.get('PRIVATE_MEDIA_TTL', '3600'))

# The Vite build of the React app. Django serves this shell for non-API routes
# on single-origin deployments (see core/views_web.spa_index).
#
# Defaults to the sibling frontend/dist of a checked-out repo. Override with the
# FRONTEND_DIST env var when the server's layout differs — e.g. when only the
# contents of backend/ were uploaded, so no sibling frontend/ exists.
def _default_frontend_dist(base_dir):
    """Locate the SPA build across the layouts we actually deploy.

    A full checkout keeps backend/ and frontend/ as siblings. Shared hosting
    often gets only the contents of backend/ uploaded to the app root, with the
    build dropped alongside as frontend_dist/. Probe for index.html rather than
    the directory, so a stale empty folder doesn't win.
    """
    candidates = (
        base_dir.parent / 'frontend' / 'dist',   # full checkout
        base_dir / 'frontend_dist',              # backend-only upload (cPanel)
    )
    for candidate in candidates:
        if (candidate / 'index.html').is_file():
            return candidate
    return candidates[0]


FRONTEND_DIST = Path(
    os.environ.get('FRONTEND_DIST') or _default_frontend_dist(BASE_DIR)
)

# Default primary key field type
# https://docs.djangoproject.com/en/5.2/ref/settings/#default-auto-field

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# --- Logging ---------------------------------------------------------------
# Django's defaults log almost nothing once DEBUG is False: errors go to
# mail_admins, ADMINS is empty, and the record is lost. DRF compounds it by
# converting exceptions into responses before django.request sees them, so API
# 4xx failures leave no trace at all — which makes a rejected upload impossible
# to diagnose from the server.
#
# Everything lands in a rotating file alongside the app, and on stderr (which
# Passenger captures). Override the directory with DJANGO_LOG_DIR.
LOG_DIR = Path(os.environ.get('DJANGO_LOG_DIR') or BASE_DIR / 'logs')
LOG_DIR.mkdir(parents=True, exist_ok=True)

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'verbose': {
            'format': '{asctime} {levelname} {name} {message}',
            'style': '{',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'verbose',
        },
        'file': {
            'class': 'logging.handlers.RotatingFileHandler',
            'filename': LOG_DIR / 'app.log',
            'maxBytes': 5 * 1024 * 1024,
            'backupCount': 5,
            'formatter': 'verbose',
            'encoding': 'utf-8',
        },
    },
    'loggers': {
        # 500s and Django-level request failures.
        'django.request': {
            'handlers': ['console', 'file'],
            'level': 'WARNING',
            'propagate': False,
        },
        # Every API error, including validation 400s.
        'api.errors': {
            'handlers': ['console', 'file'],
            'level': 'WARNING',
            'propagate': False,
        },
        # Provider calls that failed — the detail a member is not shown.
        'payments': {
            'handlers': ['console', 'file'],
            'level': 'WARNING',
            'propagate': False,
        },
    },
}

# Demo seeders (seed_demo, seed_platform) fill the database with fictional
# cooperatives, members, invoices and users. Allowed everywhere except
# production, where config/settings/prod.py turns it off; the commands refuse
# to run without --i-know-this-is-production there.
DEMO_SEEDING_ALLOWED = True

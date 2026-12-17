"""
Django settings for HR_management project.
"""

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

# Load environment variables from a local .env file (if present) so DB
# credentials etc. don't have to be set in the OS environment. Safe no-op
# in production where real environment variables are used instead.
from dotenv import load_dotenv
load_dotenv(BASE_DIR / '.env')

SECRET_KEY = os.environ.get(
    "DJANGO_SECRET_KEY",
    "django-insecure-af^fer9mep9gg^j6q_c(a%%63)&)5292q5ihgs&lm^7$g#xq)9",
)

DEBUG = os.environ.get("DJANGO_DEBUG", "True") == "True"

ALLOWED_HOSTS = [h.strip() for h in os.environ.get("DJANGO_ALLOWED_HOSTS", "*").split(",") if h.strip()]

# Comma-separated https origins Django should trust for CSRF (your App Service URL),
# e.g. https://hr-ats.azurewebsites.net
CSRF_TRUSTED_ORIGINS = [o.strip() for o in os.environ.get("DJANGO_CSRF_TRUSTED_ORIGINS", "").split(",") if o.strip()]

# If set (e.g. talentdesk.turnb.com), page views on any other host are
# redirected here - see HR_management/middleware.py::CanonicalHostMiddleware.
# Blank = no redirect.
CANONICAL_HOST = os.environ.get("DJANGO_CANONICAL_HOST", "").strip()

# Azure App Service terminates TLS at the front end; trust the forwarded proto
# so Django knows the request is HTTPS (correct redirects, secure cookies).
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")


INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.humanize',
    'jobs',
    'candidates',
    'interviews',
    'dashboard',
    'notifications',
    'prompts',
    'email_templates',
    'chatbot',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'HR_management.middleware.CanonicalHostMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',  # serves static files in production
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'HR_management.middleware.NoCacheForAuthenticatedMiddleware',
    # Remembers the Vacancy / open-only filter across pages until it's changed,
    # cleared, the user signs in/out, or the browser closes.
    'dashboard.sticky_filter.StickyFilterMiddleware',
    # Checks newly arrived candidates (incl. careers-mailbox ones the stored
    # procedure inserts directly) against the 6-month same-vacancy repeat rule.
    'candidates.duplicate_rule.DuplicateRuleMiddleware',
    # Who-changed-what history for login accounts (dashboard/user_audit.py).
    'dashboard.user_audit.AccountAuditMiddleware',
]

ROOT_URLCONF = 'HR_management.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'dashboard.context_processors.role_flags',
                'notifications.context_processors.unread_notifications',
            ],
        },
    },
]

WSGI_APPLICATION = 'HR_management.wsgi.application'


# Database
# Defaults to SQLite so `migrate && runserver` works with zero setup.
# Set DB_ENGINE=postgres (+ DB_NAME/DB_USER/DB_PASSWORD/DB_HOST/DB_PORT) to
# switch to PostgreSQL, or use an Azure SQL compatible ODBC engine the same way.
DB_ENGINE = os.environ.get("DB_ENGINE", "sqlite")

# `manage.py test` ALWAYS uses SQLite, whatever .env says. Running it against
# Azure SQL makes Django create a `test_hr_recruitment` database there, which
# Azure provisions as General Purpose 2 vCore (~Rs.1,450/day) and which is
# left behind if the run is interrupted. That happened on 2026-09-09 and again
# on 2026-11-12 (billed until 2026-11-25) - this guard makes it impossible.
import sys as _sys
if len(_sys.argv) > 1 and _sys.argv[1] == "test":
    DB_ENGINE = "sqlite"

if DB_ENGINE == "postgres":
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': os.environ.get("DB_NAME", "hr_recruitment"),
            'USER': os.environ.get("DB_USER", "postgres"),
            'PASSWORD': os.environ.get("DB_PASSWORD", ""),
            'HOST': os.environ.get("DB_HOST", "localhost"),
            'PORT': os.environ.get("DB_PORT", "5432"),
        }
    }
elif DB_ENGINE in ("mssql", "azure", "azuresql"):
    # Azure SQL Database (or any Microsoft SQL Server) via mssql-django + ODBC.
    # Connection Timeout is generous because a serverless free-tier database
    # can take ~30-60s to wake from auto-pause on the first request.
    DATABASES = {
        'default': {
            'ENGINE': 'mssql',
            'NAME': os.environ.get("DB_NAME", "hr_recruitment"),
            'USER': os.environ.get("DB_USER", ""),
            'PASSWORD': os.environ.get("DB_PASSWORD", ""),
            'HOST': os.environ.get("DB_HOST", ""),
            'PORT': os.environ.get("DB_PORT", "1433"),
            'OPTIONS': {
                'driver': os.environ.get("DB_ODBC_DRIVER", "ODBC Driver 18 for SQL Server"),
                # Generous login timeout so the first request can wait for the
                # serverless database to wake from auto-pause instead of erroring.
                'connection_timeout': 60,
                'extra_params': (
                    "Encrypt=yes;TrustServerCertificate=no;Connection Timeout=60;"
                ),
            },
        }
    }
else:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'db.sqlite3',
        }
    }

# Ask the ATS's run_sql tool (chatbot/sql_tool.py) runs the AI's queries as a
# separate read-only login that can only SELECT from the ask_* views (see
# chatbot/sql/create_reader.sql). Without ASKATS_DB_USER/ASKATS_DB_PASSWORD
# on Azure SQL the tool is simply switched off. On SQLite (local dev, tests)
# it uses the main database with PRAGMA query_only. It never creates a
# database: TEST MIRROR points it at the default one.
ASKATS_SQL_ALIAS = None
if DB_ENGINE in ("mssql", "azure", "azuresql") and os.environ.get("ASKATS_DB_USER") \
        and os.environ.get("ASKATS_DB_PASSWORD"):
    DATABASES['askats_ro'] = {
        **DATABASES['default'],
        'USER': os.environ["ASKATS_DB_USER"],
        'PASSWORD': os.environ["ASKATS_DB_PASSWORD"],
        'OPTIONS': {**DATABASES['default']['OPTIONS'], 'query_timeout': 20},
        'TEST': {'MIRROR': 'default'},
    }
    ASKATS_SQL_ALIAS = 'askats_ro'
elif DB_ENGINE == "sqlite":
    ASKATS_SQL_ALIAS = 'default'


AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]


LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'Asia/Kolkata'
USE_I18N = True
USE_TZ = True


# Static files (WhiteNoise serves them directly from the app in production)
STATIC_URL = 'static/'
STATICFILES_DIRS = [BASE_DIR / 'static']
STATIC_ROOT = BASE_DIR / 'staticfiles'
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedStaticFilesStorage"},
}

# Media (CV uploads). On Azure App Service set MEDIA_ROOT=/home/media so uploads
# persist across restarts/deploys (the /home volume is persisted).
MEDIA_URL = 'media/'
MEDIA_ROOT = os.environ.get("MEDIA_ROOT", BASE_DIR / 'media')

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# --- Bulk Upload CV -> `cv-parse-single` Logic App -------------------------
# HTTP POST URL of the Logic App trigger that reads one CV (Form Recognizer +
# Azure OpenAI) and returns the extracted fields. Contains a SAS signature, so
# keep it in app settings / .env, never in the repo. Setup: logic_apps/README.md.
# Unset = bulk upload records every file as an error and creates no candidates.
LOGIC_APP_CV_PARSER_URL = os.environ.get("LOGIC_APP_CV_PARSER_URL", "")
# Seconds to wait for one CV (the workflow answers 202 + Location if it needs
# longer than the trigger's synchronous window, and the client polls that).
CV_PARSER_TIMEOUT = int(os.environ.get("CV_PARSER_TIMEOUT", "180"))
# Whether the Logic App also files the CV in the SharePoint "Resume Received"
# folder and returns a sharing link (stored on the candidate as resume_url).
CV_PARSER_UPLOAD_TO_SHAREPOINT = os.environ.get("CV_PARSER_UPLOAD_TO_SHAREPOINT", "True") == "True"
BULK_UPLOAD_MAX_FILES = int(os.environ.get("BULK_UPLOAD_MAX_FILES", "25"))

# --- Outbound email -> `Send-Email-Notifier` Logic App ----------------------
# HTTP POST URL of a small Logic App that sends mail via the same Office 365
# connection already authorized for careers@turnb.com (reused from the CV
# Logic Apps) - no SMTP password needed. Contains a SAS signature, so keep it
# in app settings / .env, never in the repo, same as LOGIC_APP_CV_PARSER_URL
# above. Unset = interview invites/rejections/interviewer notifications are
# not sent (see candidates/logic_app_mail.py).
LOGIC_APP_EMAIL_SENDER_URL = os.environ.get("LOGIC_APP_EMAIL_SENDER_URL", "")

# --- Interviewer calendar -> `Interview-Calendar` Logic App ------------------
# HTTP POST URL of a Logic App that creates/moves/cancels a Teams meeting on
# careers@turnb.com's calendar with the interviewer as attendee, through the
# same authorized Office 365 connection (its "Send an HTTP request" action ->
# Microsoft Graph /me/events) - no admin-consented Graph app needed. Contains
# a SAS signature, same handling as the URLs above. Unset = no calendar
# blocking (see interviews/calendar_sync.py).
LOGIC_APP_CALENDAR_URL = os.environ.get("LOGIC_APP_CALENDAR_URL", "")
BULK_UPLOAD_MAX_MB = int(os.environ.get("BULK_UPLOAD_MAX_MB", "10"))

# --- Score Candidates -> Azure OpenAI (direct) ------------------------------
# Unlike CV parsing, scoring needs no OCR/SharePoint step - the JD and the
# candidate profile are already text in the database - so this calls the same
# Azure OpenAI resource the Logic App uses directly over REST, no Logic App
# round trip. Unset AZURE_OPENAI_ENDPOINT/KEY = the Score Candidates tab is
# disabled with a message telling HR what to configure.
AZURE_OPENAI_ENDPOINT = os.environ.get("AZURE_OPENAI_ENDPOINT", "")
AZURE_OPENAI_KEY = os.environ.get("AZURE_OPENAI_KEY", "")
AZURE_OPENAI_SCORING_DEPLOYMENT = os.environ.get("AZURE_OPENAI_SCORING_DEPLOYMENT", "cv-data-agent")
# candidates/cv_extraction.py's per-CV read is pure structured-field
# extraction (name/email/education/experience into a fixed JSON shape) -
# a much smaller model handles this as well as the flagship one at a
# fraction of the cost, unlike match_scoring.py's holistic candidate-vs-JD
# judgement call, which stays on AZURE_OPENAI_SCORING_DEPLOYMENT. Deployment
# created 2026-09-25 (gpt-4.1-mini - gpt-4o-mini itself is deprecated for
# new deployments) specifically for this.
AZURE_OPENAI_EXTRACTION_DEPLOYMENT = os.environ.get("AZURE_OPENAI_EXTRACTION_DEPLOYMENT", "cv-extraction-mini")
# 2024-08-01-preview+ is required for structured outputs (response_format:
# json_schema), which match_scoring.py relies on for a guaranteed-valid reply.
AZURE_OPENAI_API_VERSION = os.environ.get("AZURE_OPENAI_API_VERSION", "2024-08-01-preview")
SCORE_CANDIDATES_TIMEOUT = int(os.environ.get("SCORE_CANDIDATES_TIMEOUT", "60"))

# --- CV Extract API -> CV-Automation-Flow-Final Logic App -------------------
# Shared secret for candidates.views.CVExtractAPIView (POST /api/cv/extract/),
# checked against the X-Api-Key header. This endpoint is called by a Logic
# App, not a browser, so it can't use the normal session login - treat this
# key as a password, same as the Logic App SAS URLs above. Unset = the
# endpoint refuses every request with 401.
CV_EXTRACT_API_KEY = os.environ.get("CV_EXTRACT_API_KEY", "")

# Largest request body Django will read (default 2.5 MB). The Logic App sends
# each attachment base64-encoded inside JSON (+~33%), so the default silently
# rejected any CV over ~1.8 MB - CVs with photos or designed layouts often are
# (seen 2026-11-14: a 7.4 MB PDF -> ~10 MB body -> the run failed). 30 MB
# covers a ~20 MB file. The extract endpoint is API-key protected and every
# other POST needs a login, so this doesn't open anything to the public.
DATA_UPLOAD_MAX_MEMORY_SIZE = int(os.environ.get("DATA_UPLOAD_MAX_MEMORY_SIZE", str(30 * 1024 * 1024)))

# --- CV storage (Azure Blob) ------------------------------------------------
# Candidates from the careers-mailbox intake flow have their CV written to
# this container (in addition to the existing SharePoint copy); Candidate.
# resume_url stores the blob's plain URL, and candidates/cv_storage.py signs
# a short-lived SAS URL on demand for viewing it. Unset = candidates whose
# resume_url happens to look like a blob URL are treated as a normal
# external link instead (falls back to "open in new tab", nothing crashes).
AZURE_STORAGE_ACCOUNT_NAME = os.environ.get("AZURE_STORAGE_ACCOUNT_NAME", "")
AZURE_STORAGE_ACCOUNT_KEY = os.environ.get("AZURE_STORAGE_ACCOUNT_KEY", "")
AZURE_STORAGE_CV_CONTAINER = os.environ.get("AZURE_STORAGE_CV_CONTAINER", "candidate-cvs")

LOGIN_URL = 'login'
LOGIN_REDIRECT_URL = 'hr_dashboard'
# Logout's redirect is role-aware (HR_management.auth_views.HRLogoutView) -
# no static LOGOUT_REDIRECT_URL needed.

# Console backend by default so "Send Invite" / notifications work without
# any setup in dev. Point EMAIL_BACKEND at django.core.mail.backends.smtp
# and set EMAIL_HOST/PORT/HOST_USER/HOST_PASSWORD for real delivery (e.g. the
# careers@turnb.com mailbox's SMTP AUTH credentials).
EMAIL_BACKEND = os.environ.get(
    "EMAIL_BACKEND", "django.core.mail.backends.console.EmailBackend"
)
DEFAULT_FROM_EMAIL = os.environ.get("DEFAULT_FROM_EMAIL", "hr@example.com")
EMAIL_HOST = os.environ.get("EMAIL_HOST", "")
EMAIL_PORT = int(os.environ.get("EMAIL_PORT", "587"))
EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = os.environ.get("EMAIL_USE_TLS", "True") == "True"
EMAIL_USE_SSL = os.environ.get("EMAIL_USE_SSL", "False") == "True"

# --- Interview invite emails --------------------------------------------
# From/CC on the interview invite sent from a candidate's profile page.
# Unset EMAIL_HOST (i.e. still on the console backend) = invites print to the
# console/log instead of actually sending, same as every other unconfigured
# integration in this app.
INTERVIEW_INVITE_FROM_EMAIL = os.environ.get("INTERVIEW_INVITE_FROM_EMAIL", "careers@turnb.com")
INTERVIEW_INVITE_CC_EMAIL = os.environ.get("INTERVIEW_INVITE_CC_EMAIL", "Amrita.Sunilkumar@turnb.com")

# --- Microsoft Graph (Phase 2 of interview scheduling) -------------------
# Auto-creates a real Teams meeting link and checks the interviewer's actual
# Outlook calendar before scheduling - see interviews/graph_client.py and
# graph_api/README.md for the Azure AD/Teams admin setup this depends on.
# Blank (the default) = graph_client.is_configured() is False and every call
# site falls back to today's manual meeting_link + same-app-only conflict
# check, same as every other unconfigured integration in this app.
GRAPH_TENANT_ID = os.environ.get("GRAPH_TENANT_ID", "")
GRAPH_CLIENT_ID = os.environ.get("GRAPH_CLIENT_ID", "")
GRAPH_CLIENT_SECRET = os.environ.get("GRAPH_CLIENT_SECRET", "")
GRAPH_ORGANIZER_EMAIL = os.environ.get("GRAPH_ORGANIZER_EMAIL", "careers@turnb.com")

# --- "Sign in with Microsoft" (HR_management/azure_auth.py) --------------
# Lets a person already added as a User here (with their role/Group already
# assigned on the Users page) sign in via the org's own Azure AD/Microsoft
# Entra ID tenant instead of a password - they must also already be added as
# an external (B2B guest) user there. A separate Azure AD app registration
# from GRAPH_* above (delegated sign-in vs. Graph's app-only calendar/Teams
# access). Blank (the default) = azure_auth.is_configured() is False, the
# "Sign in with Microsoft" button is hidden, and password sign-in works
# exactly as before.
AZURE_AD_TENANT_ID = os.environ.get("AZURE_AD_TENANT_ID", "")
AZURE_AD_CLIENT_ID = os.environ.get("AZURE_AD_CLIENT_ID", "")
AZURE_AD_CLIENT_SECRET = os.environ.get("AZURE_AD_CLIENT_SECRET", "")

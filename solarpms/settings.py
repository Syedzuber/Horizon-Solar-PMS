from pathlib import Path
from decouple import config, Csv
import dj_database_url

BASE_DIR = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------------------
# Security — all sourced from environment variables via python-decouple
# ---------------------------------------------------------------------------

SECRET_KEY = config('SECRET_KEY')
DEBUG = config('DEBUG', default=False, cast=bool)

# ALLOWED_HOSTS must include the Railway public domain in production
# e.g. ALLOWED_HOSTS=your-app.up.railway.app,localhost
ALLOWED_HOSTS = config('ALLOWED_HOSTS', cast=Csv())

# Alphanumeric token checked on every incoming Zoho webhook request
ZOHO_WEBHOOK_SECRET = config('ZOHO_WEBHOOK_SECRET', default='')

# LEAD-1: the read-only Zoho CRM connection of send_new_leads (projects/zoho_client.py).
# Set in Railway only; blank anywhere else, where the command then stops before any call.
ZOHO_CLIENT_ID     = config('ZOHO_CLIENT_ID', default='')
ZOHO_CLIENT_SECRET = config('ZOHO_CLIENT_SECRET', default='')
ZOHO_REFRESH_TOKEN = config('ZOHO_REFRESH_TOKEN', default='')
# API name of the Leads "Next Action" pick list, shown under a lead's follow-up date.
# Blank = not shown. Letters, digits and underscore only (leads_daily.check_field).
ZOHO_LEAD_NEXT_ACTION_FIELD = config('ZOHO_LEAD_NEXT_ACTION_FIELD', default='')

# ---------------------------------------------------------------------------
# Supabase file storage
# ---------------------------------------------------------------------------

SUPABASE_URL    = config('SUPABASE_URL', default='')
SUPABASE_KEY    = config('SUPABASE_KEY', default='')
SUPABASE_BUCKET = config('SUPABASE_BUCKET', default='solarpms-files')  # Bucket for all project/task files
# Separate PRIVATE bucket for OPEX design artifacts (surveys, and CAD/BOQ from Part 3).
# Objects here are reachable only via a short-lived signed URL minted per request; no URL
# is ever stored. SUPABASE_BUCKET above stays public and is untouched.
SUPABASE_DESIGN_BUCKET = config('SUPABASE_DESIGN_BUCKET', default='Horizon-PMS-Design')
# PRIVATE bucket for contractor bill PDFs (D-A40), served only by expiring signed links.
# DEFAULT EMPTY, deliberately unlike the design bucket: empty means bill storage is OFF —
# a bill PDF upload is refused with a message and no link is minted, and nothing else in
# the app changes. projects/bill_storage.py reads it at call time.
SUPABASE_BILLS_BUCKET = config('SUPABASE_BILLS_BUCKET', default='')
# PRIVATE bucket for the vendor's challan documents attached to a delivery challan
# (DC-B2), served only by expiring signed links. DEFAULT EMPTY, as the bills bucket:
# empty means a challan with a document attached is refused with a message, and a
# challan without one is created as before. projects/delivery_storage.py reads it at
# call time.
SUPABASE_DELIVERY_BUCKET = config('SUPABASE_DELIVERY_BUCKET', default='')

# FIN-M-B5-3 — the client receipt screens' off-switch (E1). OFF BY DEFAULT: while False
# the milestone card shows no "Record receipt" button and the record page answers 404 for
# everyone. Turned on at the B5 release (B5-2 to B5-6 and B5-8 together), because main
# may be pushed before the pages that count receipts exist. Read by
# projects/receipts.receipts_live(); the receipt writers do not read it.
CLIENT_RECEIPTS_LIVE = config('CLIENT_RECEIPTS_LIVE', default=False, cast=bool)

# CX-B1 (F3) — the off-switch for the four project close actions (cancel, undo, Mark
# Completed, reopen). OFF BY DEFAULT: while False no button is shown and the four POST
# views refuse, because main may be pushed before CX-B2 and CX-B3 (lists, readers, O&M).
# Turned on at the CX release. Read by projects/project_status.close_actions_live(); the
# writers, the task gate and the label do not read it.
PROJECT_CLOSE_ACTIONS_LIVE = config('PROJECT_CLOSE_ACTIONS_LIVE', default=False, cast=bool)

# OCF-B1 (A11) — the Order Confirmation form's off-switch. OFF BY DEFAULT: while False the
# page answers 404 for everyone, the project page and the task row show no link, and no
# extra query runs, because main may be pushed before the later sessions (cost, confirm,
# send). Read by projects/order_confirmation.order_confirmation_live().
ORDER_CONFIRMATION_LIVE = config('ORDER_CONFIRMATION_LIVE', default=False, cast=bool)

# GRN-V0 — THROWAWAY unboxing-video prototype (projects/video_proto.py), for a one-week
# field test on SE phones. Delete these three lines with the prototype.
#   VIDEO_PROTO_ENABLED  off by default; off means every prototype URL answers 404.
#   VIDEO_PROTO_TESTERS  comma-separated usernames who may record; the Admin role always may.
#   VIDEO_PROTO_BUCKET   a bucket of its own, PRIVATE; never the delivery bucket. Empty, or
#                        the same name as any SUPABASE_*_BUCKET above, means uploads are refused.
VIDEO_PROTO_ENABLED = config('VIDEO_PROTO_ENABLED', default=False, cast=bool)
VIDEO_PROTO_TESTERS = config('VIDEO_PROTO_TESTERS', default='', cast=Csv())
VIDEO_PROTO_BUCKET  = config('VIDEO_PROTO_BUCKET', default='')

# How long (days) to keep soft-deleted files before purge_deleted_files hard-deletes them
FILE_RETENTION_DAYS        = config('FILE_RETENTION_DAYS', default=90, cast=int)

# Raised from Django default (2.5 MB) to support multi-file uploads up to 20 MB each
DATA_UPLOAD_MAX_MEMORY_SIZE = 104857600  # 100 MB
FILE_UPLOAD_MAX_MEMORY_SIZE = 104857600  # 100 MB

# ---------------------------------------------------------------------------
# CSRF — must include the Railway domain so POST forms are not rejected
# ---------------------------------------------------------------------------

# e.g. CSRF_TRUSTED_ORIGINS=https://your-app.up.railway.app,http://localhost
CSRF_TRUSTED_ORIGINS = config('CSRF_TRUSTED_ORIGINS', default='http://localhost').split(',')

# Required for Railway (and most reverse-proxy setups) so Django sees HTTPS correctly
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')

# ---------------------------------------------------------------------------
# Application definition
# ---------------------------------------------------------------------------

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'whitenoise.runserver_nostatic',  # Serves static files in development too — avoids STATIC_URL 404s
    'django.contrib.staticfiles',
    'django.contrib.humanize',
    'projects',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',  # Must come immediately after SecurityMiddleware
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'solarpms.middleware.AdminAccessMiddleware',  # Custom: restricts /admin/ to staff users
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'solarpms.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'projects.context_processors.notifications',  # Injects unread_count into every template
                'projects.context_processors.home_url',  # Injects the user's own dashboard URL for the Home control
                'projects.context_processors.stock_location_nav',  # can_manage_stock_locations, for the Warehouses nav entry
                'projects.context_processors.vendor_nav',  # can_view_vendor_list, for the Vendors entry in the Masters menu
                'projects.context_processors.payment_queue_nav',  # can_view_payment_queue, for the Payments nav entry (O5)
                'projects.context_processors.purchases_nav',  # can_view_purchases_workspace, for the Purchases & payments nav entry (O8a)
                'projects.context_processors.site_dashboard_nav',  # can_view_site_dashboard, for the Site Dashboard nav entry (DASH-B2)
                'projects.context_processors.approvals_nav',  # can_view_approvals, for the Approvals nav entry (Approvals S2a)
                'projects.context_processors.reports_nav',  # can_view_reports, for the Reports nav entry (RPT-B2a)
                'projects.context_processors.om_nav',  # can_view_om_residential, for the O&M nav entry (OM-R-B1)
                'projects.context_processors.typed_date_bounds',  # typed_date_min / typed_date_max for date inputs
            ],
        },
    },
]

WSGI_APPLICATION = 'solarpms.wsgi.application'

# ---------------------------------------------------------------------------
# Database — URL-based config; Railway injects DATABASE_URL automatically
# ---------------------------------------------------------------------------

DATABASES = {
    'default': dj_database_url.config(
        default=config('DATABASE_URL')
    )
}

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'Asia/Kolkata'  # IST — all datetimes stored as UTC, displayed as IST
USE_I18N = True
USE_TZ = True

# ---------------------------------------------------------------------------
# Static files — WhiteNoise serves compressed, cached static assets
# ---------------------------------------------------------------------------

STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
STATICFILES_STORAGE = 'whitenoise.storage.CompressedManifestStaticFilesStorage'

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# ---------------------------------------------------------------------------
# Caches
# ---------------------------------------------------------------------------
# STOR-B1a (19 Dec 2026, Q2). `default` is exactly what Django used before this block
# existed (no CACHES setting = one LocMemCache), so nothing that already relies on it
# changes. `signed_links` holds the one-hour storage links signed for photos shown on a
# page (supabase_storage.inline_links), so a repeat view reuses them instead of asking
# storage again. Its own alias because LocMem's default cap is 300 entries and one task
# page alone can need 67. Per worker and emptied on every deploy: accepted — a miss
# only costs one more signing call, never a wrong link.
CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
    },
    'signed_links': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'signed-links',
        'OPTIONS': {'MAX_ENTRIES': 10000},   # ~400 bytes a link: about 4 MB per worker
    },
}

# ---------------------------------------------------------------------------
# Notification channels
# ---------------------------------------------------------------------------

# Interakt (WhatsApp via Meta Business API)
# Set in Railway env vars; leave blank locally — send_notification() logs 'failed' gracefully.
INTERAKT_API_KEY = config('INTERAKT_API_KEY', default='')

# ZeptoMail (transactional email — Zoho)
# Domain verification (SPF + DKIM) must complete before any email will send.
ZEPTOMAIL_API_KEY    = config('ZEPTOMAIL_API_KEY', default='')
ZEPTOMAIL_FROM_EMAIL = config('ZEPTOMAIL_FROM_EMAIL', default='noreply@horizonrenewablepower.com')

# Origin of every absolute link in a message (T1; closes DEFERRED G2). Read by
# notify.absolute_url(), utils.SITE_BASE_URL, and the getattr() in send_eod_digest and
# send_morning_task_report. The default is the host those links have always used. Before
# setting it to another domain, that domain must be in ALLOWED_HOSTS and
# CSRF_TRUSTED_ORIGINS, or its links answer 400 and its forms fail the CSRF check.
APP_BASE_URL = config('APP_BASE_URL', default='https://horizon-solar-pms-production.up.railway.app')

# Reply-to on every ZeptoMail email, digests included (T3a), and the address the
# base_email footer names. The From address is a no-reply mailbox, so without this a
# reply is lost. Must be on a domain verified in ZeptoMail (horizonrenewablepower.com).
NOTIFY_REPLY_TO = config('NOTIFY_REPLY_TO', default='pms@horizonrenewablepower.com')

# EOD aggregate (company-wide) digest recipients — fixed addresses, not UserProfiles.
# Mirrors the Santosh-for-Finance hardcoding pattern. Zuber MUST replace both
# placeholders (env vars ADMIN_DIGEST_EMAIL / HR_DIGEST_EMAIL, or edit here) with real
# addresses before production; send_eod_digest refuses the aggregate send while either
# still contains "REPLACE_WITH". For NotificationLog to record these sends, the address
# should match a real user account's email (see notifications.send_aggregate_email).
ADMIN_DIGEST_EMAIL = config('ADMIN_DIGEST_EMAIL', default='REPLACE_WITH_ACTUAL_ADMIN_EMAIL')
HR_DIGEST_EMAIL    = config('HR_DIGEST_EMAIL',    default='REPLACE_WITH_ACTUAL_HR_EMAIL')
# NOTE: CEO is NOT a fixed digest address. CEO is its own UserProfile.role, and CEO accounts
# already exist in the system, so send_eod_digest resolves CEO aggregate recipients DYNAMICALLY
# from role='CEO' active users (supports multiple CEOs). No CEO_DIGEST_EMAIL config needed.

# EOD individual-digest hard role exclusions (UserProfile.role stored values). These roles
# never receive a personal digest regardless of activity — they already get the company-wide
# aggregate email above, so a personal digest is redundant (NOT an activity/low-involvement
# decision). Values must match UserProfile.ROLE_CHOICES exactly. 'BD' is deliberately absent —
# BD is handled by the open-work gating in send_eod_digest, not a hard exclusion.
EOD_DIGEST_EXCLUDED_ROLES = ['CEO', 'Admin', 'System Admin']

# Contractor attendance "not logged" alert (ATT-B4, send_attendance_alerts).
ATTENDANCE_ALERT_SKIP_WEEKDAYS = [6]    # Python weekday numbers (Monday = 0); 6 = Sunday
ATTENDANCE_ALERT_SITE_LIST_LIMIT = 15   # site codes named in one message, then "and N more"
# The WhatsApp leg is sent by the command itself, outside notify(), so the event's Admin
# switch cannot pause it; this does. Stays False until the Interakt template
# 'contractor_attendance_missing' is approved and phone-tested.
ATTENDANCE_ALERT_WHATSAPP_ENABLED = config('ATTENDANCE_ALERT_WHATSAPP_ENABLED', default=False, cast=bool)

# DASH-B4: whether the retired PM / SCM / Finance / bare-CEO dashboards and /landing/ 302
# Site Dashboard users to their own landing (decorators.retired_for_site_dashboard):
# /dashboard/sites/, or /finance/ for Finance since FIN-D-B1. An environment
# variable so it can be turned off on Railway with no code change: set
# RETIRED_DASHBOARDS_REDIRECT=False and the old pages serve their own roles again. Login
# and Home still go to each user's landing either way (that is get_user_dashboard, not this).
# Tests that exercise an old page set it False with @override_settings. Removed with the
# old views in the deletion commit.
RETIRED_DASHBOARDS_REDIRECT = config('RETIRED_DASHBOARDS_REDIRECT', default=True, cast=bool)

# SendGrid fallback — uncomment in notifications.py _send_email() if ZeptoMail stalls
# SENDGRID_API_KEY = config('SENDGRID_API_KEY', default='')

# ---------------------------------------------------------------------------
# Auth redirects
# ---------------------------------------------------------------------------

LOGIN_URL = '/login/'
LOGIN_REDIRECT_URL = '/dashboard/admin/'
LOGOUT_REDIRECT_URL = '/login/'

# ---------------------------------------------------------------------------
# Messages — map Django's ERROR level to Bootstrap's 'danger' CSS class
# ---------------------------------------------------------------------------

from django.contrib.messages import constants as message_constants
MESSAGE_TAGS = {
    message_constants.ERROR: 'danger',
}

# ---------------------------------------------------------------------------
# Logging — explicit config required; without it Zoho webhook errors are
# swallowed silently (discovered in production debugging)
# ---------------------------------------------------------------------------

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
        },
    },
    'root': {
        'handlers': ['console'],
        'level': 'INFO',
    },
}

ADMIN_DIGEST_EMAIL = 'smzk07@gmail.com'
HR_DIGEST_EMAIL = 'shweta@horizonrenewablepower.com'
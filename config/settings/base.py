"""Base Django settings for Examine."""
import os
from datetime import timedelta
from pathlib import Path

import dj_database_url
import environ
from corsheaders.defaults import default_headers as cors_default_headers
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent.parent

# Load backend/.env into os.environ. The explicit path matters: bare load_dotenv()
# searches upward from the *current working directory*, so it would miss the file
# whenever the server is started from the repo root instead of backend/.
load_dotenv(BASE_DIR / '.env')

env = environ.Env(
    DEBUG=(bool, False),
    ALLOWED_HOSTS=(list, ['localhost', '127.0.0.1']),
    CORS_ALLOWED_ORIGINS=(list, ['http://localhost:3000']),
    ACCESS_TOKEN_LIFETIME_MINUTES=(int, 30),
    REFRESH_TOKEN_LIFETIME_DAYS=(int, 7),
    MAX_UPLOAD_SIZE_MB=(int, 2),
    EMAIL_PORT=(int, 587),
    EMAIL_USE_TLS=(bool, True),
    EMAIL_TIMEOUT=(int, 10),
    PASSWORD_RESET_TIMEOUT=(int, 3600),
    SENTRY_DSN=(str, ''),
    SENTRY_ENVIRONMENT=(str, 'production'),
    SENTRY_TRACES_SAMPLE_RATE=(float, 0.1),
    CSP_REPORT_URI=(str, ''),
)

environ.Env.read_env(BASE_DIR / '.env')

SECRET_KEY = env('SECRET_KEY', default='dev-secret-key-change-in-production')
JWT_SIGNING_KEY = env('JWT_SIGNING_KEY', default=SECRET_KEY)
DEBUG = env('DEBUG')
ALLOWED_HOSTS = env('ALLOWED_HOSTS')

DJANGO_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
]

THIRD_PARTY_APPS = [
    'rest_framework',
    'rest_framework_simplejwt',
    'rest_framework_simplejwt.token_blacklist',
    'corsheaders',
    'django_filters',
]

LOCAL_APPS = [
    'apps.authentication',
    'apps.quizzes',
    'apps.taking',
]

INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + LOCAL_APPS

MIDDLEWARE = [
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'csp.middleware.CSPMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'config.urls'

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
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'
ASGI_APPLICATION = 'config.asgi.application'

# Database — Docker PostgreSQL only. NO default is provided on purpose: if
# DATABASE_URL is unset/misloaded, Django must fail loudly at startup rather than
# silently fall back to a hardcoded localhost:5432, which could hit the native
# Windows PostgreSQL. DATABASE_URL is always supplied by backend/.env (host runs,
# localhost:15432) or docker-compose (container runs, db:5432).
DATABASES = {
    'default': dj_database_url.config(
        default=os.getenv('DATABASE_URL'),
        conn_max_age=0,
        conn_health_checks=True,
    ),
}
DATABASES['default']['ATOMIC_REQUESTS'] = True

# Authentication
AUTH_USER_MODEL = 'authentication.User'

AUTHENTICATION_BACKENDS = [
    'django.contrib.auth.backends.ModelBackend',
]

# The one place the password length lives. Every serializer reads it from here via
# settings.PASSWORD_MIN_LENGTH, and the frontend mirrors it in src/lib/password.ts —
# when those drift, the form accepts a password the API then rejects.
PASSWORD_MIN_LENGTH = 8

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
     'OPTIONS': {'min_length': PASSWORD_MIN_LENGTH}},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

# Django REST Framework
REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': (
        'rest_framework_simplejwt.authentication.JWTAuthentication',
    ),
    'DEFAULT_PERMISSION_CLASSES': (
        'rest_framework.permissions.IsAuthenticated',
    ),
    'DEFAULT_PAGINATION_CLASS': 'rest_framework.pagination.PageNumberPagination',
    'PAGE_SIZE': 20,
    'DEFAULT_FILTER_BACKENDS': (
        'django_filters.rest_framework.DjangoFilterBackend',
        'rest_framework.filters.SearchFilter',
        'rest_framework.filters.OrderingFilter',
    ),
    'DEFAULT_THROTTLE_CLASSES': (
        'rest_framework.throttling.AnonRateThrottle',
        'rest_framework.throttling.UserRateThrottle',
        'rest_framework.throttling.ScopedRateThrottle',
    ),
    'DEFAULT_THROTTLE_RATES': {
        'anon': '60/minute',
        'user': '1000/hour',
        'login': '5/minute',
        'password_reset': '3/hour',
        'password_setup': '5/hour',
        # Public, unauthenticated endpoints. Creating a test and starting an
        # attempt both need no account, so rate limits are the only thing
        # standing between them and abuse.
        'test_create': '60/hour',
        'test_admin_login': '10/minute',
        'admin_invite': '30/hour',
        'attempt_start': '30/hour',
    },
}

# Simple JWT
SIMPLE_JWT = {
    'ACCESS_TOKEN_LIFETIME': timedelta(minutes=env('ACCESS_TOKEN_LIFETIME_MINUTES')),
    'REFRESH_TOKEN_LIFETIME': timedelta(days=env('REFRESH_TOKEN_LIFETIME_DAYS')),
    'ROTATE_REFRESH_TOKENS': True,
    'BLACKLIST_AFTER_ROTATION': True,
    'ALGORITHM': 'HS256',
    'SIGNING_KEY': JWT_SIGNING_KEY,
    'AUTH_HEADER_TYPES': ('Bearer',),
    'USER_ID_FIELD': 'id',
    'USER_ID_CLAIM': 'user_id',
    'TOKEN_TYPE_CLAIM': 'token_type',
}

# CORS
# Overridden by the CORS_ALLOWED_ORIGINS env var in any real deployment.
CORS_ALLOWED_ORIGINS = [
    "http://localhost:5173",  # vite dev
    "http://localhost:3000",
]
CORS_ALLOW_CREDENTIALS = True

# The two credentials this product invented travel in custom headers, and a
# header the preflight does not name is a header the browser refuses to send.
# Without these two lines every builder and every attempt request fails before
# it leaves the browser — and fails as a network error, so the UI can only say
# "cannot reach the server" while curl, which does not do preflights, works
# perfectly. Allowing the origin is not enough; headers are a separate list.
CORS_ALLOW_HEADERS = (
    *cors_default_headers,
    'x-test-token',     # admin of one exam, from its password
    'x-attempt-token',  # one candidate's attempt in progress
)

# Frontend URL (used in password reset emails)
FRONTEND_URL = env('FRONTEND_URL', default='http://localhost:5173')

# SMTP email (backend selected per-environment; production uses real SMTP)
EMAIL_HOST = env('EMAIL_HOST', default='')
EMAIL_PORT = env('EMAIL_PORT')
EMAIL_USE_TLS = env('EMAIL_USE_TLS')
EMAIL_HOST_USER = env('EMAIL_HOST_USER', default='')
EMAIL_HOST_PASSWORD = env('EMAIL_HOST_PASSWORD', default='')
EMAIL_TIMEOUT = env('EMAIL_TIMEOUT')

# Default From email; use the authenticated SMTP account when no sender is specified.
DEFAULT_FROM_EMAIL = env(
    'DEFAULT_FROM_EMAIL',
    default=EMAIL_HOST_USER or 'noreply@examine.local',
)

# Password reset link validity (seconds)
PASSWORD_RESET_TIMEOUT = env('PASSWORD_RESET_TIMEOUT')

# Sentry error tracking (env-gated; initialised only in production.py)
SENTRY_DSN = env('SENTRY_DSN')
SENTRY_ENVIRONMENT = env('SENTRY_ENVIRONMENT')
SENTRY_TRACES_SAMPLE_RATE = env('SENTRY_TRACES_SAMPLE_RATE')

# Content Security Policy violation report endpoint (optional)
CSP_REPORT_URI = env('CSP_REPORT_URI')

# Internationalization
LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'Asia/Kolkata'
USE_I18N = True
USE_TZ = True

# Static and media files
STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
STATICFILES_STORAGE = 'whitenoise.storage.CompressedManifestStaticFilesStorage'

MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'

MAX_UPLOAD_SIZE_MB = env('MAX_UPLOAD_SIZE_MB')
MAX_UPLOAD_SIZE_BYTES = MAX_UPLOAD_SIZE_MB * 1024 * 1024
DATA_UPLOAD_MAX_MEMORY_SIZE = MAX_UPLOAD_SIZE_BYTES
FILE_UPLOAD_MAX_MEMORY_SIZE = MAX_UPLOAD_SIZE_BYTES

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Logging
if os.environ.get('VERCEL') == '1':
    LOG_DIR = Path('/tmp')
else:
    LOG_DIR = BASE_DIR / 'logs'
    LOG_DIR.mkdir(exist_ok=True)

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'verbose': {
            'format': '{levelname} {asctime} {module} {process:d} {thread:d} {message}',
            'style': '{',
        },
        'simple': {
            'format': '{levelname} {message}',
            'style': '{',
        },
    },
    'handlers': {
        'console': {
            'level': 'INFO',
            'class': 'logging.StreamHandler',
            'formatter': 'simple',
        },
        'file': {
            'level': 'INFO',
            'class': 'logging.handlers.RotatingFileHandler',
            'filename': LOG_DIR / 'app.log',
            'maxBytes': 10 * 1024 * 1024,
            'backupCount': 5,
            'formatter': 'verbose',
        },
    },
    'root': {
        'handlers': ['console', 'file'],
        'level': 'INFO',
    },
    'loggers': {
        'django': {
            'handlers': ['console', 'file'],
            'level': 'INFO',
            'propagate': False,
        },
        'apps': {
            'handlers': ['console', 'file'],
            'level': 'DEBUG' if DEBUG else 'INFO',
            'propagate': False,
        },
    },
}

# Automatically configure CORS and ALLOWED_HOSTS for Vercel
if os.environ.get('VERCEL') == '1':
    ALLOWED_HOSTS = ['.vercel.app', 'localhost', '127.0.0.1']
    if os.environ.get('ALLOWED_HOSTS'):
        for host in os.environ.get('ALLOWED_HOSTS').split(','):
            h = host.strip()
            if h and h not in ALLOWED_HOSTS:
                ALLOWED_HOSTS.append(h)
    
    CORS_ALLOW_ALL_ORIGINS = True
    CORS_ORIGIN_ALLOW_ALL = True

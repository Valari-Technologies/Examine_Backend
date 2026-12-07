"""Settings for running the test suite.

The development settings switch to a real SMTP backend as soon as credentials
are present in ``.env``, so any test that triggers a password-reset or
notification email tries to talk to the mail server and the run hangs until it
times out. Tests must never reach the network, so this module pins the
in-memory mail backend.

Run with::

    DJANGO_SETTINGS_MODULE=config.settings.test python manage.py test tests

``DATABASE_URL`` is still taken from the environment, so the same command can
run against PostgreSQL in CI or a throwaway SQLite file locally.
"""
from .base import *  # noqa: F401, F403

DEBUG = False
ALLOWED_HOSTS = ['*']

# No network. Mail lands in django.core.mail.outbox for assertions.
EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'

# The suite creates a lot of users; the default hasher dominates the runtime.
PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']

# Throttling is not under test and would make request-heavy tests flaky.
REST_FRAMEWORK = {  # noqa: F405
    **REST_FRAMEWORK,  # noqa: F405
    'DEFAULT_THROTTLE_RATES': {
        'anon': '100000/minute',
        'user': '100000/minute',
        'login': '100000/minute',
        'password_reset': '100000/minute',
        'password_setup': '100000/minute',
        'test_create': '100000/minute',
        'test_admin_login': '100000/minute',
        'admin_invite': '100000/minute',
        'attempt_start': '100000/minute',
    },
}

# Keep uploads out of the real media tree.
MEDIA_ROOT = BASE_DIR / 'test_media'  # noqa: F405

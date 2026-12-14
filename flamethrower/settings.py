import os
import secrets
import tempfile
from pathlib import Path

from .permission_judge import enabled as permission_judge_enabled

PERMISSION_JUDGE_ENABLED = permission_judge_enabled()
PROJECT_PATH = Path(os.environ.get("FLAMETHROWER_PROJECT", Path.cwd())).resolve()
LOCAL_API_TOKEN = ""
SECRET_KEY = os.environ.get("FLAMETHROWER_SECRET_KEY") or secrets.token_urlsafe(48)
DEBUG = False
ALLOWED_HOSTS = ["127.0.0.1", "localhost", "[::1]"]

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.messages",
    "django.contrib.sessions",
    "django.contrib.staticfiles",
    "tasks",
]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
ROOT_URLCONF = "flamethrower.urls"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "tasks.context_processors.pending_acp_status",
            ]
        },
    }
]
WSGI_APPLICATION = "flamethrower.wsgi.application"
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": PROJECT_PATH / ".flamethrower" / "tasks.sqlite3",
        # A file database, unlike shared-cache :memory:, waits on locks instead of failing when
        # scheduler and agent threads write concurrently with the test thread.
        "TEST": {"NAME": str(Path(tempfile.gettempdir()) / f"flamethrower-test-{os.getpid()}.sqlite3")},
    }
}
TIME_ZONE = "UTC"
USE_TZ = True
STATIC_URL = "/static/"
MEDIA_URL = "/media/"
MEDIA_ROOT = PROJECT_PATH / ".flamethrower" / "media"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

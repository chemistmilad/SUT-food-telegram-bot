import secrets
from pathlib import Path
from urllib.parse import urlparse

from django.db.backends.signals import connection_created
import config

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = config.data_dir()
DATA_DIR.mkdir(parents=True, exist_ok=True)


def _load_or_create_secret_key():
    env_key = config.django_secret_key()
    if env_key:
        return env_key
    secret_path = DATA_DIR / ".django_secret"
    if secret_path.exists():
        return secret_path.read_text(encoding="utf-8").strip()
    key = secrets.token_urlsafe(50)
    secret_path.write_text(key, encoding="utf-8")
    secret_path.chmod(0o600)
    return key


SECRET_KEY = _load_or_create_secret_key()
DEBUG = False

ALLOWED_HOSTS = ["127.0.0.1", "localhost"]
if config.ngrok_domain():
    ALLOWED_HOSTS.append(config.ngrok_domain())
if config.webhook_base_url():
    # ngrok forwards the public host; keep it allowed even when NGROK_DOMAIN
    # is not set separately.
    base_host = urlparse(config.webhook_base_url()).hostname
    if base_host and base_host not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append(base_host)

CSRF_TRUSTED_ORIGINS = []
if config.webhook_base_url():
    CSRF_TRUSTED_ORIGINS.append(config.webhook_base_url())

SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
USE_X_FORWARDED_HOST = True

INSTALLED_APPS = [
    "django.contrib.contenttypes",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "panel",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

# The panel has no session/DB-backed auth, so keep flash messages in a signed
# cookie instead of pulling in django.contrib.sessions.
MESSAGE_STORAGE = "django.contrib.messages.storage.cookie.CookieStorage"

ROOT_URLCONF = "panel_project.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "panel_project.wsgi.application"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": str(DATA_DIR / "db.sqlite3"),
        "OPTIONS": {"timeout": 20},
    }
}


def _enable_sqlite_wal(sender, connection, **kwargs):
    if connection.vendor == "sqlite":
        cursor = connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA synchronous=NORMAL;")


connection_created.connect(_enable_sqlite_wal)

LANGUAGE_CODE = "en-us"
TIME_ZONE = "Asia/Tehran"
USE_I18N = True
USE_TZ = True
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
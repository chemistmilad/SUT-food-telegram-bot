"""
config.py

Central configuration loader and validator.

Every environment variable is read here, through a function, at call time.
No other module touches ``os.environ`` or loads dotenv.

Design notes
------------
* .env is loaded exactly once, here, tolerantly: a missing file is not an
  error (the container gets its variables from env_file).
* Validation errors raise ConfigError with an actionable message.
* Secrets are never included in error messages or logs.
"""

import logging
import os
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv


logger = logging.getLogger("foodPlanChecker.config")

# Load a local .env file if present. Inside Docker the variables come from
# env_file, so a missing .env must not be an error. This is the only place
# dotenv is loaded.
load_dotenv(Path(__file__).resolve().with_name(".env"))

DEFAULT_TELEGRAM_API_BASE = "https://api.telegram.org"
ALLOWED_PROXY_SCHEMES = ("socks5h", "socks5", "socks4a", "socks4", "http", "https")

_TRUE_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"0", "false", "no", "off"}

_runtime_proxy_getter = None


def set_runtime_proxy_getter(getter):
    global _runtime_proxy_getter
    _runtime_proxy_getter = getter


class ConfigError(RuntimeError):
    """Raised when an environment variable is missing or invalid."""


def _get(name, default=None):
    value = os.getenv(name)
    if value is None:
        return default
    value = value.strip()
    return value if value else default


def _as_float(name, default):
    raw = _get(name)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number, got {raw!r}")


def _as_int(name, default):
    raw = _get(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be an integer, got {raw!r}")


def _as_bool(name, default):
    raw = _get(name)
    if raw is None:
        return default
    value = raw.lower()
    if value in _TRUE_VALUES:
        return True
    if value in _FALSE_VALUES:
        return False
    raise ConfigError(f"{name} must be a boolean (1/0), got {raw!r}")

def validate_proxy_url(raw):
    """Validate and normalize a proxy URL, or return None if blank."""
    if raw is None:
        return None
    raw = raw.strip()
    if not raw:
        return None
    parsed = urlparse(raw)
    if parsed.scheme.lower() not in ALLOWED_PROXY_SCHEMES:
        raise ConfigError(
            "Proxy URL must start with one of "
            f"{', '.join(ALLOWED_PROXY_SCHEMES)}:// (got {parsed.scheme!r})"
        )
    if not parsed.hostname:
        raise ConfigError("Proxy URL is missing a host")
    return raw


def env_proxy_url():
    """Return initial seed proxy URL from .env (used only before panel settings exist)."""
    return validate_proxy_url(_get("TELEGRAM_PROXY_URL"))


def proxy_url():
    """Return active proxy URL from the panel settings, or None when disabled."""
    if _runtime_proxy_getter is not None:
        return validate_proxy_url(_runtime_proxy_getter())
    return env_proxy_url()

def telegram_api_base():
    return (_get("TELEGRAM_API_BASE", DEFAULT_TELEGRAM_API_BASE) or "").rstrip("/")


def telegram_token():
    return _get("TELEGRAM_BOT_TOKEN")


def owner_id():
    """Return the owner id as a string, or None when unset."""
    return _get("TELEGRAM_OWNER_ID")

def panel_username():
    return _get("PANEL_USERNAME", "admin")


def panel_password():
    return _get("PANEL_PASSWORD")


def django_secret_key():
    return _get("DJANGO_SECRET_KEY")

def webhook_secret():
    return _get("TELEGRAM_WEBHOOK_SECRET")


def allow_insecure_webhook():
    """
    Return True when ALLOW_INSECURE_WEBHOOK explicitly accepts an open endpoint.

    This is an opt-out for local experiments only: without it an empty
    TELEGRAM_WEBHOOK_SECRET is a hard configuration error whenever a public
    WEBHOOK_BASE_URL is configured.
    """
    return (_get("ALLOW_INSECURE_WEBHOOK", "") or "").lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _normalize_http_url(name, value):
    if value is None:
        return None
    if not value.startswith("https://") and not value.startswith("http://"):
        raise ConfigError(f"{name} must be an http(s) URL, got {value!r}")
    return value.rstrip("/")


def webhook_base_url():
    return _normalize_http_url("WEBHOOK_BASE_URL", _get("WEBHOOK_BASE_URL"))


def ngrok_domain():
    return _get("NGROK_DOMAIN")


def webhook_path():
    return (_get("WEBHOOK_PATH", "/telegram/webhook") or "").rstrip("/") or (
        "/telegram/webhook"
    )


def webhook_host():
    # Bound to loopback by default: ngrok runs with host networking and
    # forwards to 127.0.0.1, so nothing needs to be exposed publicly.
    return _get("WEBHOOK_HOST", "127.0.0.1")


def webhook_port():
    return _as_int("WEBHOOK_PORT", 8080)


def webhook_url():
    """Return the full public webhook URL, or None when unconfigured."""
    base = webhook_base_url()
    if not base:
        return None
    return f"{base}{webhook_path()}"


def connect_timeout():
    return _as_float("TELEGRAM_CONNECT_TIMEOUT", 5.0)


def read_timeout():
    return _as_float("TELEGRAM_READ_TIMEOUT", 20.0)


def request_timeout():
    """Return the (connect, read) timeout tuple used by requests."""
    return (connect_timeout(), read_timeout())


def max_attempts():
    return max(1, _as_int("TELEGRAM_MAX_ATTEMPTS", 3))


def health_max_last_ok_age():
    """
    Maximum accepted age (seconds) of the last non-error cycle for /healthz.

    Defaults to one week because the watcher may legitimately sleep from
    Monday 21:00 until the next Monday once every hall has been announced.
    """
    return _as_float("HEALTH_MAX_LAST_OK_AGE", 604800.0)


# -- runtime data / polling ------------------------------------------------


def data_dir():
    """Return the runtime data directory (DATA_DIR, default /data)."""
    return Path(_get("DATA_DIR", "/data"))


def poll_interval():
    """
    Seconds to wait between poll cycles.

    One dining hall is checked per cycle, so this is also the gap between two
    checks of the same hall.
    """
    return _as_float("POLL_INTERVAL", 30.0)


def debug_dump():
    """True when DEBUG_DUMP asks for an HTML dump of parse failures."""
    return _as_bool("DEBUG_DUMP", False)


def app_uid():
    """Fallback uid used when the data directory is owned by root."""
    return _as_int("APP_UID", 1000)


def app_gid():
    """Fallback gid used when the data directory is owned by root."""
    return _as_int("APP_GID", 1000)


# -- dining credentials ----------------------------------------------------


def dining_username():
    return _get("DINING_USERNAME")


def dining_password():
    return _get("DINING_PASSWORD")


def dining_credentials():
    """Return (username, password); raise ConfigError when either is missing."""
    username = dining_username()
    password = dining_password()
    if not username or not password:
        raise ConfigError("DINING_USERNAME or DINING_PASSWORD is missing")
    return username, password


# -- ntfy ------------------------------------------------------------------


def ntfy_url():
    """Base ntfy URL without a trailing slash (topic is appended)."""
    return (_get("NTFY_URL") or "").rstrip("/")


def ntfy_topic():
    return _get("NTFY_TOPIC") or ""


def ntfy_token():
    return _get("NTFY_TOKEN") or ""


def ntfy_configured():
    """True when both NTFY_URL and NTFY_TOPIC are set."""
    return bool(ntfy_url() and ntfy_topic())


def validate_webhook_config():
    """
    Validate the public webhook settings for a deployment.

    Returns a list of human-readable warnings (never secrets). Raises
    ConfigError when the configuration is unusable.
    """
    warnings = []
    base = webhook_base_url()
    domain = ngrok_domain()

    if base and domain:
        base_host = urlparse(base).hostname or ""
        if base_host != domain:
            raise ConfigError(
                "WEBHOOK_BASE_URL host "
                f"({base_host!r}) must equal NGROK_DOMAIN ({domain!r}). "
                "Set WEBHOOK_BASE_URL=https://<NGROK_DOMAIN>."
            )
    elif base and not domain:
        raise ConfigError(
            "NGROK_DOMAIN must be set when WEBHOOK_BASE_URL is set "
            "(the ngrok container needs the same static domain)."
        )
    elif domain and not base:
        warnings.append(
            "NGROK_DOMAIN is set but WEBHOOK_BASE_URL is not; "
            "the webhook cannot be registered."
        )

    if base and urlparse(base).scheme != "https":
        warnings.append(
            "WEBHOOK_BASE_URL should use https:// because Telegram only "
            "delivers webhooks to HTTPS URLs."
        )

    if not webhook_secret():
        if base and not allow_insecure_webhook():
            raise ConfigError(
                "TELEGRAM_WEBHOOK_SECRET must be set when WEBHOOK_BASE_URL is "
                "set (generate one with `openssl rand -hex 32`). Set "
                "ALLOW_INSECURE_WEBHOOK=1 only to accept unauthenticated "
                "webhook calls."
            )
        warnings.append(
            "TELEGRAM_WEBHOOK_SECRET is empty; the webhook endpoint will "
            "accept any caller. Set it for a public deployment."
        )

    return warnings


def describe_proxy(proxy=None):
    """
    Return (ok, message) describing the configured Telegram proxy.

    ``proxy`` defaults to the configured value. With no proxy this is a direct
    connection and always reported as usable. The proxy is not dialed here.
    """
    try:
        configured = proxy if proxy is not None else proxy_url()
    except ConfigError as exc:
        return False, str(exc)

    if not configured:
        return True, "no proxy configured (direct Telegram connection)"
    return True, f"proxy configured as {urlparse(configured).scheme}"



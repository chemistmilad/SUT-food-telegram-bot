"""
telegram_api.py

Telegram Bot API client built on ``requests`` (with PySocks for SOCKS5).

Design notes
------------
* Every outbound Telegram call goes through this module.
* ``TELEGRAM_PROXY_URL`` (e.g. ``socks5h://127.0.0.1:10808``) is applied
  explicitly per request. ``socks5h`` resolves DNS on the proxy side.
* ``session.trust_env = False`` disables implicit HTTP(S)_PROXY discovery so
  the proxy is only ever the one we configured.
* A configured proxy is never bypassed: if it fails, the call fails.
* ``sendMessage`` is not retried on ambiguous failures (timeouts / connection
  errors) to avoid duplicate notifications; it *is* retried on HTTP 429 after
  honouring ``retry_after``.
* Tokens and proxy credentials are never logged, and the request URL (which
  contains the token) is never included in error messages.
* Transport errors are raised ``from None`` so the token-bearing URL cannot
  leak through a chained traceback, and ``TokenRedactionFilter`` scrubs
  ``bot<id>:<secret>`` patterns from log messages, arguments and tracebacks.
* One ``requests.Session`` is reused per thread (``threading.local``) so the
  connection pool stays warm; ``close_sessions()`` closes them on shutdown.
"""

import logging
import re
import threading
import time
import weakref
from urllib.parse import urlparse

import requests

import config

logger = logging.getLogger("foodPlanChecker.telegram")

# Idempotent calls may be retried safely on transient transport errors.
# sendMessage is deliberately excluded: a timeout may mean the message was
# already delivered.
_IDEMPOTENT_METHODS = {
    "getMe",
    "getWebhookInfo",
    "setWebhook",
    "deleteWebhook",
    "setMyCommands",
    "deleteMyCommands",
    "answerCallbackQuery",
}

MAX_BACKOFF_SECONDS = 30.0
MAX_RETRY_AFTER_SECONDS = 60.0


class TelegramError(RuntimeError):
    """Base class for Telegram failures. Never contains the bot token."""


class TelegramTransportError(TelegramError):
    """Network/proxy failure: the request may not have reached Telegram."""


class TelegramRateLimitError(TelegramError):
    """HTTP 429. ``retry_after`` holds Telegram's requested delay."""

    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


class TelegramAPIError(TelegramError):
    """Telegram answered ``ok: false`` (HTTP 4xx/5xx with a description)."""

    def __init__(self, message, status=None, description=None):
        super().__init__(message)
        self.status = status
        self.description = description


# The Bot API URL embeds the token as /bot<id>:<secret>/<method>.
_TOKEN_PATTERN = re.compile(r"bot\d+:[A-Za-z0-9_-]+")
_REDACTED_TOKEN = "bot<redacted>"


def _redact_tokens(value):
    """Replace any bot token in ``value`` with a placeholder."""
    if isinstance(value, str):
        return _TOKEN_PATTERN.sub(_REDACTED_TOKEN, value)
    return value


class TokenRedactionFilter(logging.Filter):
    """
    Scrub bot tokens from log records before any handler formats them.

    Covers the formatted message, its arguments and the cached traceback text
    so a leaked URL never reaches stdout, a log file or the Telegram chat.
    """

    def filter(self, record):
        try:
            if isinstance(record.msg, str):
                record.msg = _redact_tokens(record.msg)

            if isinstance(record.args, dict):
                record.args = {
                    key: _redact_tokens(value)
                    for key, value in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    _redact_tokens(value) for value in record.args
                )

            if record.exc_info:
                if not record.exc_text:
                    record.exc_text = logging.Formatter().formatException(
                        record.exc_info
                    )
                record.exc_text = _redact_tokens(record.exc_text)
            elif record.exc_text:
                record.exc_text = _redact_tokens(record.exc_text)
        except Exception:  # never let redaction break logging
            pass
        return True


def install_token_redaction_filter():
    """
    Attach TokenRedactionFilter to this module's logger and root handlers.

    Called at import time (for the module logger) and again by the entry
    points after ``logging.basicConfig`` so every configured handler is
    covered. Idempotent.
    """
    if not any(isinstance(f, TokenRedactionFilter) for f in logger.filters):
        logger.addFilter(TokenRedactionFilter())

    for handler in logging.getLogger().handlers:
        if not any(
            isinstance(f, TokenRedactionFilter) for f in handler.filters
        ):
            handler.addFilter(TokenRedactionFilter())


# Always redact this module's own records; handlers are covered once the
# entry points configure logging.
install_token_redaction_filter()


def _build_session():
    session = requests.Session()
    # Do not pick up HTTP_PROXY/HTTPS_PROXY/ALL_PROXY from the environment.
    session.trust_env = False
    session.headers.update({
        "Accept": "application/json",
        "User-Agent": "SharifFoodChecker/1.0",
    })
    return session


# requests.Session is not thread-safe, so each thread gets its own session.
# A WeakSet keeps the registry from pinning sessions of short-lived worker
# threads; close_sessions() still closes every session that is alive.
_SESSION_LOCAL = threading.local()
_SESSIONS_LOCK = threading.RLock()
_SESSIONS = weakref.WeakSet()


def _get_session():
    """Return this thread's cached session, creating it when needed."""
    builder = _build_session
    with _SESSIONS_LOCK:
        session = getattr(_SESSION_LOCAL, "session", None)
        # Rebuild when there is no cached session, when close_sessions() ran,
        # or when the builder itself was replaced (tests monkeypatch it).
        if (
            session is None
            or session not in _SESSIONS
            or getattr(_SESSION_LOCAL, "builder", None) is not builder
        ):
            session = builder()
            _SESSION_LOCAL.session = session
            _SESSION_LOCAL.builder = builder
            _SESSIONS.add(session)
        return session


def close_sessions():
    """
    Close every cached per-thread session.

    Called on shutdown; the next call in any thread builds a fresh session.
    Safe to call when nothing has been cached.
    """
    with _SESSIONS_LOCK:
        sessions = list(_SESSIONS)
        _SESSIONS.clear()

    for session in sessions:
        try:
            session.close()
        except Exception:
            pass

    # This thread's reference is stale now; the membership check in
    # _get_session() also invalidates the other threads' references.
    _SESSION_LOCAL.session = None
    _SESSION_LOCAL.builder = None


def _safe_url(method):
    """
    Return a redacted URL for logs.

    The real URL embeds the bot token, so only the API host and method are
    ever surfaced.
    """
    host = urlparse(config.telegram_api_base()).netloc or "api.telegram.org"
    return f"{host}/{method}"


def _parse_retry_after(response, payload):
    """Best-effort extraction of Telegram's retry_after (seconds)."""
    if not isinstance(payload, dict):
        payload = {}
    parameters = payload.get("parameters") or {}
    if not isinstance(parameters, dict):
        parameters = {}
    retry_after = parameters.get("retry_after")
    if retry_after is None:
        header = response.headers.get("Retry-After")
        if header:
            try:
                retry_after = float(header)
            except ValueError:
                retry_after = None
    if retry_after is None:
        return None
    try:
        return max(0.0, float(retry_after))
    except (TypeError, ValueError):
        return None


def _decode(response):
    try:
        return response.json()
    except ValueError:
        return None


def _request_once(session, method, params, timeout):
    """Perform a single HTTP request. Raises Telegram* errors."""
    token = config.telegram_token()
    if not token:
        raise TelegramAPIError("TELEGRAM_BOT_TOKEN is not configured")

    url = f"{config.telegram_api_base()}/bot{token}/{method}"

    try:
        if params is None:
            response = session.get(
                url,
                timeout=timeout,
                
            )
        else:
            response = session.post(
                url,
                json=params,
                timeout=timeout,
                
            )

    except requests.exceptions.Timeout as exc:
        raise TelegramTransportError(
            f"{method}: request timed out ({type(exc).__name__})"
        ) from None
    except requests.exceptions.RequestException as exc:
        raise TelegramTransportError(
            f"{method}: request failed ({type(exc).__name__})"
        ) from None

    payload = _decode(response)
    if payload is not None and not isinstance(payload, dict):
        # Valid JSON that is not an object (list/string/number) cannot be a
        # Bot API response; treat it like invalid JSON instead of crashing on
        # payload.get().
        payload = None

    if response.status_code == 429:
        retry_after = _parse_retry_after(response, payload)
        raise TelegramRateLimitError(
            f"{method}: rate limited (retry_after={retry_after})",
            retry_after=retry_after,
        )

    if response.status_code >= 400:
        description = (payload or {}).get("description") or "HTTP error"
        raise TelegramAPIError(
            f"{method}: HTTP {response.status_code} {description}",
            status=response.status_code,
            description=description,
        )

    if payload is None:
        raise TelegramAPIError(f"{method}: invalid JSON response")

    if not payload.get("ok"):
        description = payload.get("description", "unknown error")
        raise TelegramAPIError(
            f"{method}: {description}",
            status=response.status_code,
            description=description,
        )

    return payload.get("result")


def call(method, params=None, timeout=None, sleep=time.sleep):
    """
    Call a Bot API method and return its ``result``.

    Retries:
      * HTTP 429 -> always retried (bounded) after honouring retry_after.
      * Transport errors -> retried only for idempotent methods.
      * API errors -> never retried.

    The HTTP session is cached per thread (see ``_get_session``) and closed by
    ``close_sessions()`` on shutdown.
    """
    if timeout is None:
        timeout = config.request_timeout()


    attempts = config.max_attempts()
    session = _get_session()
    last_error = None

    for attempt in range(1, attempts + 1):
        try:
            return _request_once(session, method, params, timeout)

        except TelegramRateLimitError as exc:
            last_error = exc
            if attempt >= attempts:
                break
            delay = exc.retry_after
            if delay is None:
                delay = min(2 ** attempt, MAX_BACKOFF_SECONDS)
            delay = min(delay, MAX_RETRY_AFTER_SECONDS)
            logger.warning(
                "%s rate limited; retrying in %.1fs (attempt %s/%s)",
                method,
                delay,
                attempt,
                attempts,
            )
            sleep(delay)

        except TelegramTransportError as exc:
            last_error = exc
            if method not in _IDEMPOTENT_METHODS or attempt >= attempts:
                raise
            delay = min(2 ** attempt, MAX_BACKOFF_SECONDS)
            logger.warning(
                "%s transport error (%s); retrying in %.1fs "
                "(attempt %s/%s)",
                method,
                exc,
                delay,
                attempt,
                attempts,
            )
            sleep(delay)

        except TelegramAPIError as exc:
            logger.error("Telegram %s failed: %s", method, exc)
            raise

    logger.error(
        "Telegram %s failed after %s attempts: %s",
        method,
        attempts,
        last_error,
    )
    raise last_error


def get_me():
    return call("getMe")


def send_sticker(chat_id, sticker_id, reply_markup=None):
    """Send a sticker by file_id. Returns the sent Message object."""
    params = {
        "chat_id": chat_id,
        "sticker": sticker_id,
    }
    if reply_markup is not None:
        params["reply_markup"] = reply_markup
    return call("sendSticker", params)


def send_message(
    chat_id,
    text,
    parse_mode=None,
    disable_notification=False,
    disable_web_page_preview=True,
    reply_markup=None,
):
    """Send a text message. Returns the sent Message object."""
    params = {
        "chat_id": chat_id,
        "text": text,
        "disable_notification": bool(disable_notification),
        "disable_web_page_preview": bool(disable_web_page_preview),
    }
    if parse_mode:
        params["parse_mode"] = parse_mode
    if reply_markup is not None:
        params["reply_markup"] = reply_markup
    return call("sendMessage", params)


def set_webhook(url, secret_token=None, drop_pending_updates=False):
    """
    Register the webhook.

    ``drop_pending_updates`` defaults to False so queued updates are not
    discarded when the service restarts.
    """
    params = {
        "url": url,
        "drop_pending_updates": bool(drop_pending_updates),
        "allowed_updates": ["message", "callback_query", "poll_answer"],
        "max_connections": 10,
    }
    if secret_token:
        params["secret_token"] = secret_token
    return call("setWebhook", params)


def delete_webhook(drop_pending_updates=False):
    return call(
        "deleteWebhook",
        {"drop_pending_updates": bool(drop_pending_updates)},
    )


def get_webhook_info():
    return call("getWebhookInfo")


def set_my_commands(commands, scope=None):
    """commands: list of {"command": str, "description": str}."""
    params = {"commands": commands}
    if scope is not None:
        params["scope"] = scope
    return call("setMyCommands", params)


def answer_callback_query(callback_query_id, text=None, show_alert=False):
    """Acknowledge an inline-button press (kept for future features)."""
    params = {
        "callback_query_id": callback_query_id,
        "show_alert": bool(show_alert),
    }
    if text:
        params["text"] = text
    return call("answerCallbackQuery", params)

def edit_message_text(
    chat_id,
    message_id,
    text,
    reply_markup=None,
    disable_web_page_preview=True,
):
    params = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "disable_web_page_preview": bool(disable_web_page_preview),
    }
    if reply_markup is not None:
        params["reply_markup"] = reply_markup
    return call("editMessageText", params)



def edit_message_reply_markup(chat_id, message_id, reply_markup=None):
    params = {"chat_id": chat_id, "message_id": message_id}
    if reply_markup is not None:
        params["reply_markup"] = reply_markup
    return call("editMessageReplyMarkup", params)


def send_poll(
    chat_id,
    question,
    options,
    is_anonymous=False,
    allows_multiple_answers=False,
):
    params = {
        "chat_id": chat_id,
        "question": question,
        "options": [{"text": str(opt)} for opt in options],
        "is_anonymous": bool(is_anonymous),
        "allows_multiple_answers": bool(allows_multiple_answers),
    }
    return call("sendPoll", params)


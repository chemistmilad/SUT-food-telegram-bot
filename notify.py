"""
notify.py

Small ntfy + Telegram notification client used by the checker.

Configuration comes from config.py (NTFY_URL, NTFY_TOPIC, NTFY_TOKEN); this
module never reads os.environ itself.

A failed notification never raises; it is logged and reported as False so the
polling loop can continue.
"""

import logging
import time
from email.header import Header

import requests

import config
import timeutil


logger = logging.getLogger("foodPlanChecker.notify")

REQUEST_TIMEOUT = (5, 15)
MAX_ATTEMPTS = 3

_subscribers_getter = None
_delivery_error_handler = None


def set_subscribers_getter(getter):
    global _subscribers_getter
    _subscribers_getter = getter


def set_delivery_error_handler(handler):
    """
    Register a callback invoked as ``handler(chat_id, exc)`` when a Telegram
    delivery fails. The panel uses it to mark users who blocked the bot (403).
    """
    global _delivery_error_handler
    _delivery_error_handler = handler


def _report_delivery_error(chat_id, exc):
    if _delivery_error_handler is None:
        return
    try:
        _delivery_error_handler(chat_id, exc)
    except Exception as handler_exc:  # never let bookkeeping break delivery
        logger.debug("Delivery error handler failed: %s", handler_exc)


def is_configured():
    """Return True when NTFY_URL and NTFY_TOPIC are both set."""
    return config.ntfy_configured()


def _encode_header(value):
    """
    RFC 2047 encode a header value so non-ASCII text works with ntfy.

    The result must be a single line: requests rejects header values that
    contain line breaks, so folded multi-line output is joined with a space.
    """
    encoded = Header(str(value), "utf-8").encode()
    return " ".join(encoded.splitlines())


def _priority_header(priority):
    """Return an ntfy Priority header value in the 1-5 range."""
    if priority is None:
        return "3"

    text = str(priority).strip().lower()
    named = {
        "min": "1",
        "low": "2",
        "default": "3",
        "high": "4",
        "urgent": "5",
    }
    if text in named:
        return named[text]

    try:
        value = int(text)
    except ValueError:
        return "3"

    return str(min(5, max(1, value)))


def _tags_header(tags):
    if not tags:
        return None
    if isinstance(tags, (list, tuple, set)):
        return ",".join(str(tag) for tag in tags)
    return str(tags)


def send(title, message, priority="default", tags=None, stop_event=None):
    """
    Send a notification through ntfy.

    ``stop_event`` (a ``threading.Event``) makes the retry backoff
    interruptible: instead of sleeping, the wait between attempts returns as
    soon as shutdown is requested. Returns True when the server accepted the
    message, otherwise False. Never raises.
    """
    try:
        base_url = config.ntfy_url()
        topic = config.ntfy_topic()

        if not base_url or not topic:
            logger.warning(
                "NTFY_URL or NTFY_TOPIC is not configured; "
                "skipping notification"
            )
            return False

        headers = {
            "Title": _encode_header(title),
            "Priority": _priority_header(priority),
        }

        tags_value = _tags_header(tags)
        if tags_value:
            headers["Tags"] = tags_value

        token = config.ntfy_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"

        url = f"{base_url}/{topic}"

        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                response = requests.post(
                    url,
                    data=str(message).encode("utf-8"),
                    headers=headers,
                    timeout=REQUEST_TIMEOUT,
                )
                if response.status_code < 400:
                    logger.info("Notification sent: %s", title)
                    return True

                logger.warning(
                    "Notification POST returned HTTP %s (attempt %s/%s)",
                    response.status_code,
                    attempt,
                    MAX_ATTEMPTS,
                )
            except requests.RequestException as exc:
                logger.warning(
                    "Notification POST failed: %s (attempt %s/%s)",
                    exc,
                    attempt,
                    MAX_ATTEMPTS,
                )

            if attempt < MAX_ATTEMPTS:
                delay = 2 ** attempt
                if stop_event is not None:
                    if stop_event.wait(delay):
                        logger.info(
                            "Notification cancelled before retry: %s", title
                        )
                        return False
                else:
                    time.sleep(delay)

        logger.error("Notification failed after %s attempts", MAX_ATTEMPTS)
        return False

    except Exception as exc:  # never let notification failures crash the loop
        logger.error("Unexpected notification error: %s", exc)
        return False


def _telegram_configured():
    """Return True when the bot token and owner chat id are both set."""
    return bool(config.telegram_token() and config.owner_id())


def send_telegram(text):
    """
    Send a message to the bot owner. Returns True on success.

    Uses the centralized Telegram client, so the SOCKS5 proxy configured via
    TELEGRAM_PROXY_URL applies here too. Imported lazily so the checker works
    without Telegram configured.
    """
    if not _telegram_configured():
        logger.warning(
            "TELEGRAM_BOT_TOKEN or TELEGRAM_OWNER_ID is not configured; "
            "skipping Telegram message"
        )
        return False

    try:
        import telegram_api

        telegram_api.send_message(config.owner_id(), text)
        logger.info("Telegram message sent")
        return True
    except Exception as exc:
        logger.error("Telegram message failed: %s", exc)
        return False

def send_telegram_to_users(chat_ids, text):
    """Send text to a list of chat IDs. Returns (delivered, failed)."""
    if not config.telegram_token():
        return 0, len(chat_ids)
    import telegram_api
    delivered = 0
    failed = 0
    for chat_id in chat_ids:
        if chat_id is None:
            continue
        try:
            telegram_api.send_message(chat_id, text)
            delivered += 1
        except Exception as exc:
            failed += 1
            logger.error("Telegram message to %s failed: %s", chat_id, exc)
            _report_delivery_error(chat_id, exc)
    return delivered, failed

def broadcast(title, body, priority="default", tags=None):
    """
    Send one notification to every configured channel (ntfy and Telegram).

    Returns a dict ``{"ntfy": bool, "telegram": bool}`` describing which
    channels accepted the message, and logs the names of the channels that
    failed. Never raises.
    """
    ntfy_ok = send(title, body, priority=priority, tags=tags)
    telegram_ok = send_telegram(f"{title}\n{body}")

    failed = [
        name
        for name, ok in (("ntfy", ntfy_ok), ("telegram", telegram_ok))
        if not ok
    ]
    if failed:
        logger.warning(
            "Notification %r failed on: %s", title, ", ".join(failed)
        )

    return {"ntfy": ntfy_ok, "telegram": telegram_ok}

def announce_published(self_name, sent_at, self_id=None):
    """Announce a published dining hall to ntfy and subscribed Telegram users."""
    title = f'برنامه هفته بعد "{self_name}" بارگذاری شد!'
    body = timeutil.format_jalali_datetime(sent_at)
    ntfy_ok = send(title, body, priority=5, tags=["fork_and_knife"])

    if self_id is not None and _subscribers_getter is not None:
        chat_ids = list(_subscribers_getter(str(self_id)))
        delivered, _ = send_telegram_to_users(chat_ids, f"{title}\n{body}")
        return {
            "ntfy": ntfy_ok,
            "telegram": delivered > 0,
            "telegram_targeted": len(chat_ids),
            "telegram_delivered": delivered,
        }

    telegram_ok = send_telegram(f"{title}\n{body}")
    return {
        "ntfy": ntfy_ok,
        "telegram": telegram_ok,
        "telegram_targeted": 1 if _telegram_configured() else 0,
        "telegram_delivered": 1 if telegram_ok else 0,
    }
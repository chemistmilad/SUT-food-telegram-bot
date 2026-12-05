"""
bot.py

Telegram bot front-end for the food-plan checker, driven by a webhook.

Design notes
------------
* Webhook (not long polling). The Django project in ``panel_project`` serves
  the webhook, the admin panel and ``/healthz`` from one process.
* TELEGRAM_OWNER_ID keeps the operational commands (``/status``, ``/check``,
  ``/start_watch``, …). Everyone else must redeem an invite code and then
  picks dining halls via inline buttons (``/start``, ``/selfs``).
* The polling loop runs in-process as a ``watcher.Watcher`` thread, so the bot
  can start/stop it without a second process racing on state.json.
* Delivery goes to ntfy (kept) *and* Telegram, both through the centralized
  clients. Telegram calls honour TELEGRAM_PROXY_URL (SOCKS5).
* The WSGI server binds to 127.0.0.1 by default; ngrok (host networking) or
  your own reverse proxy forwards the public HTTPS domain to it.

Environment
-----------
    TELEGRAM_BOT_TOKEN       bot token from @BotFather
    TELEGRAM_OWNER_ID        numeric Telegram user id allowed to use the bot
    TELEGRAM_WEBHOOK_SECRET  secret_token echoed back by Telegram
    WEBHOOK_BASE_URL         public https URL, must match NGROK_DOMAIN
    WEBHOOK_HOST / WEBHOOK_PORT   bind address (default 127.0.0.1:8080)
    WEBHOOK_PATH             path prefix (default /telegram/webhook)
"""

import hmac
import logging
import os
import sys
import threading
import time

import config
import cycle
import dining_auth
import notify
import state
import telegram_api
import timeutil
import watcher


logger = logging.getLogger("foodPlanChecker.bot")

MAX_BODY_BYTES = 64 * 1024
# Bounded pool for slow commands so they never block the webhook handler.
MAX_WORKERS = 4
# Remember recent update ids to drop Telegram's duplicate deliveries.
MAX_SEEN_UPDATES = 500
WEBHOOK_RETRY_SECONDS = 15
WEBHOOK_RETRY_MAX_SECONDS = 300


USER_HELP_TEXT = (
    "1️⃣ انتخاب کن میخوای از قرارگرفتن برنامه کدوم سلف ها خبردار بشی: /selfs\n"
    "2️⃣ مرحله دومی وجود نداره خبردار میشی دیگه"
)

# Owner-only operational commands.
OWNER_HELP_TEXT = (
    "🤖 پنل مدیریت ربات برنامه غذای شریف\n\n"
    "دستورهای مدیریتی:\n"
    "/status — وضعیت فعلی\n"
    "/check — بررسی فوری همه سلف‌ها\n"
    "/start_watch — شروع بررسی خودکار\n"
    "/stop_watch — توقف بررسی خودکار\n"
    "/reset — شروع دوره جدید (پاک کردن وضعیت)\n"
    "/refresh — به‌روزرسانی فهرست سلف‌ها\n"
    "/test — ارسال پیام آزمایشی\n\n"
    "دستورهای کاربری:\n"
    "/selfs — انتخاب سلف‌های مورد نظر\n"
    "/halls — فهرست سلف‌ها\n"
    "/help — همین راهنما\n"
)

# Commands shown to every registered user.
USER_COMMANDS = [
    {"command": "start", "description": "شروع و انتخاب سلف‌ها"},
    {"command": "selfs", "description": "تغییر سلف‌های انتخابی"},
    {"command": "halls", "description": "فهرست سلف‌ها"},
    {"command": "help", "description": "راهنما"},
]

# Additional commands visible only in the owner's chat.
OWNER_ONLY_COMMANDS = [
    {"command": "status", "description": "وضعیت فعلی"},
    {"command": "check", "description": "بررسی فوری همه سلف‌ها"},
    {"command": "start_watch", "description": "شروع بررسی خودکار"},
    {"command": "stop_watch", "description": "توقف بررسی خودکار"},
    {"command": "reset", "description": "شروع دوره جدید"},
    {"command": "refresh", "description": "به‌روزرسانی فهرست سلف‌ها"},
    {"command": "test", "description": "پیام آزمایشی"},
]

# Backwards-compatible alias: the full owner menu.
COMMANDS = USER_COMMANDS + OWNER_ONLY_COMMANDS


def _owner_id():
    return config.owner_id()


def _is_owner(user_id):
    """Only the configured owner may use the bot (constant-time compare)."""
    owner = _owner_id()
    if not owner or user_id is None:
        return False
    return hmac.compare_digest(str(user_id).encode(), owner.encode())


class WorkerPool:
    """
    Bounded background executor.

    Slow commands (/check, /refresh) and webhook updates run here so the
    webhook handler can answer Telegram immediately. At most ``size`` tasks run
    concurrently; when the pool is saturated, submit() refuses the task
    (returns False) so the caller can ask Telegram to retry instead of
    silently dropping work. /check additionally serialises itself through
    SERVICE._check_lock.
    """

    def __init__(self, size=MAX_WORKERS):
        self._semaphore = threading.BoundedSemaphore(size)
        self._threads = []
        self._lock = threading.Lock()

    def submit(self, fn, *args, **kwargs):
        """Run ``fn`` in the background. Returns False when saturated."""
        if not self._semaphore.acquire(blocking=False):
            logger.warning("Worker pool saturated; dropping task")
            return False

        def _runner():
            try:
                fn(*args, **kwargs)
            except Exception as exc:
                logger.exception("Background task failed: %s", exc)
            finally:
                self._semaphore.release()

        thread = threading.Thread(target=_runner, daemon=True)
        with self._lock:
            self._threads = [t for t in self._threads if t.is_alive()]
            self._threads.append(thread)
        thread.start()
        return True

    def join(self, timeout=15.0):
        with self._lock:
            threads = list(self._threads)
        deadline = time.monotonic() + timeout
        for thread in threads:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            thread.join(timeout=remaining)


class SeenUpdates:
    """Small bounded set of recently accepted update ids."""

    def __init__(self, capacity=MAX_SEEN_UPDATES):
        self._capacity = capacity
        self._order = []
        self._set = set()
        self._lock = threading.Lock()

    def is_seen(self, update_id):
        """Return True when the id was already accepted."""
        if update_id is None:
            return False
        with self._lock:
            return update_id in self._set

    def mark_seen(self, update_id):
        """Remember an id. Returns True when it was not seen before."""
        if update_id is None:
            return True
        with self._lock:
            if update_id in self._set:
                return False
            self._set.add(update_id)
            self._order.append(update_id)
            while len(self._order) > self._capacity:
                self._set.discard(self._order.pop(0))
            return True

    def first_seen(self, update_id):
        """Return True the first time an id is seen, False on duplicates."""
        if update_id is None:
            return True
        return self.mark_seen(update_id)


WORKERS = WorkerPool()
SEEN_UPDATES = SeenUpdates()
_SHUTDOWN = threading.Event()
# Set once Telegram accepted the webhook URL; reported by /healthz.
_WEBHOOK_REGISTERED = threading.Event()


class BotService:
    """Holds the long-lived auth session and the watcher thread."""

    def __init__(self):
        self.auth = None
        self.watcher = None
        self._lock = threading.Lock()
        self._check_lock = threading.Lock()
        # True once this process has been asked to run the watcher, so
        # /healthz can tell "never started" apart from "died".
        self._watcher_expected = False
        # True after a deliberate /stop_watch, so the health check does not
        # treat the stopped thread as a failure.
        self._watcher_stopped = False

    def ensure_auth(self):
        if self.auth is None:
            self.auth = dining_auth.DiningAuth()
        return self.auth

    def start_watcher(self):
        with self._lock:
            if self.watcher is None:
                self.watcher = watcher.Watcher(self.ensure_auth())
            self._watcher_expected = True
            self._watcher_stopped = False
            return self.watcher.start()

    def stop_watcher(self):
        with self._lock:
            if self.watcher is None:
                return False
            stopped = self.watcher.stop()
            if stopped:
                self._watcher_stopped = True
            return stopped

    def watcher_running(self):
        return self.watcher is not None and self.watcher.is_running()

    def watcher_expected(self):
        """True when this process is responsible for running the watcher."""
        return self._watcher_expected

    def watcher_deliberately_stopped(self):
        """True when the watcher was stopped through /stop_watch."""
        return self._watcher_stopped

    # -- read-only views ----------------------------------------------
    def status_text(self):
        now = timeutil.now_tehran()
        current_start, next_start = cycle.cycle_bounds(now)
        state_data = state.load_state()
        done = state_data.get("selfs", {}) if state_data.get("cycle") == (
            current_start.date().isoformat()
        ) else {}

        selfs = state.load_selfs() or []
        lines = [
            "📊 وضعیت",
            f"بررسی خودکار: {'روشن ✅' if self.watcher_running() else 'خاموش ⛔'}",
            f"دوره فعلی: {timeutil.format_jalali_datetime(current_start)} (تهران)",
            f"دوره بعدی: {timeutil.format_jalali_datetime(next_start)} (تهران)",
            f"سلف‌های اعلام‌شده: {len(done)} از {len(selfs)}",
        ]

        if self.watcher is not None and self.watcher.last_cycle_at is not None:
            lines.append(
                "آخرین بررسی: "
                + timeutil.format_jalali_datetime(self.watcher.last_cycle_at)
            )
            outcome = self.watcher.last_outcome
            if outcome is not None:
                lines.append(
                    "نتیجه آخرین بررسی: " + cycle.RESULT_LABELS[outcome.result]
                )

        if done:
            lines.append("")
            lines.append("اعلام‌شده‌ها:")
            for item in done.values():
                lines.append(f"• {item.get('name', '?')}")

        return "\n".join(lines)

    def halls_text(self):
        selfs = state.load_selfs() or []
        if not selfs:
            return "فهرستی ذخیره نشده است. دستور /refresh را بزنید."
        lines = [f"🍽 سلف‌ها ({len(selfs)}):"]
        lines.extend(f"• {item['name']} ({item['id']})" for item in selfs)
        return "\n".join(lines)


SERVICE = BotService()


def _reply(chat_id, text, reply_markup=None):
    try:
        telegram_api.send_message(chat_id, text, reply_markup=reply_markup)
    except Exception as exc:
        logger.error("Could not reply to %s: %s", chat_id, exc)


# Telegram rejects messages longer than 4096 characters; keep a margin.
MAX_MESSAGE_CHARS = 4000


def _split_message(text, limit=MAX_MESSAGE_CHARS):
    """
    Split ``text`` into chunks of at most ``limit`` characters.

    Chunks end on line boundaries where possible; a single line longer than
    the limit is hard-split so no chunk can exceed it.
    """
    text = str(text or "")
    if len(text) <= limit:
        return [text]

    chunks = []
    current = ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if len(current) + len(line) > limit:
            chunks.append(current)
            current = line
        else:
            current += line

    if current:
        chunks.append(current)
    return chunks


def _reply_long(chat_id, text):
    """Send ``text`` as one or more messages, splitting on line boundaries."""
    for chunk in _split_message(text):
        _reply(chat_id, chunk)


def _run_check_all():
    """Check every dining hall once and return a Persian summary."""
    auth = SERVICE.ensure_auth()
    selfs = dining_auth.get_selfs(auth)
    lines = ["🔎 بررسی فوری:"]
    published = 0
    for item in selfs:
        outcome = cycle.run_cycle(auth, item["id"])
        label = cycle.RESULT_LABELS[outcome.result]
        if outcome.result is cycle.Result.PUBLISHED:
            published += 1
        lines.append(f"• {item['name']}: {label}")
    lines.append("")
    lines.append(f"بارگذاری‌شده: {published} از {len(selfs)}")
    return "\n".join(lines)


def _check_job(chat_id):
    """Background job for /check. Serialised so runs never overlap."""
    if not SERVICE._check_lock.acquire(blocking=False):
        _reply_long(chat_id, "⏳ یک بررسی در حال اجراست؛ بعداً تلاش کنید.")
        return
    try:
        _reply_long(chat_id, _run_check_all())
    except Exception as exc:
        _reply_long(chat_id, f"❌ خطا در بررسی: {exc}")
    finally:
        SERVICE._check_lock.release()


def _refresh_job(chat_id):
    """Background job for /refresh."""
    try:
        selfs = dining_auth.get_selfs(SERVICE.ensure_auth(), refresh=True)
        _reply_long(chat_id, f"✅ {len(selfs)} سلف ذخیره شد.")
    except Exception as exc:
        _reply_long(chat_id, f"❌ خطا در به‌روزرسانی: {exc}")
def _panel_services():
    import panel.services as services
    return services


def _send_selfs_picker(chat_id, user_id):
    selfs = state.load_selfs()
    if not selfs:
        try:
            selfs = dining_auth.get_selfs(SERVICE.ensure_auth())
        except Exception:
            selfs = []
    if not selfs:
        _reply(chat_id, "فهرست سلف‌ها هنوز آماده نیست؛ کمی بعد /selfs را بزنید.")
        return
    try:
        markup = _panel_services().build_selfs_keyboard(user_id, selfs)
    except Exception as exc:
        logger.error("Could not build the dining-hall keyboard: %s", exc)
        _reply(chat_id, "❌ ساخت فهرست سلف‌ها ناموفق بود؛ دوباره تلاش کنید.")
        return
    _reply(
        chat_id,
        "از قرار گرفتن برنامه کدوم سلف ها میخوای باخبر بشی؟ 🍽",
        reply_markup=markup,
    )


def handle_user_command(chat_id, user_id, text):
    parts = (text or "").strip().split()
    if not parts:
        return
    command = parts[0].split("@", 1)[0].lower()

    if command in ("/start", "/selfs"):
        _send_selfs_picker(chat_id, user_id)
        return
    if command == "/halls":
        _reply_long(chat_id, SERVICE.halls_text())
        return
    if command == "/help":
        _reply_long(chat_id, USER_HELP_TEXT)
        return
    _reply_long(
        chat_id,
        "میفهمم ها ولی متوجه نمیشم ☹️\n اگه کمک میخوای از این استفاده کن: /help\n اگه نکته خاصی هم هست به آیدی بیو پیام بده"
    )


def handle_command(chat_id, text):
    """Owner command dispatcher (keeps all existing owner commands + /selfs)."""
    parts = (text or "").strip().split()
    if not parts:
        return
    command = parts[0].split("@", 1)[0].lower()

    if command == "/start":
        _reply_long(chat_id, OWNER_HELP_TEXT)
        _send_selfs_picker(chat_id, chat_id)
        return
    if command == "/selfs":
        _send_selfs_picker(chat_id, chat_id)
        return

    if command == "/status":
        _reply_long(chat_id, SERVICE.status_text())
        return

    if command == "/halls":
        _reply_long(chat_id, SERVICE.halls_text())
        return

    if command == "/help":
        _reply_long(chat_id, OWNER_HELP_TEXT)
        return

    if command == "/check":
        _reply_long(chat_id, "⏳ در حال بررسی همه سلف‌ها…")
        WORKERS.submit(_check_job, chat_id)
        return

    if command == "/start_watch":
        try:
            started = SERVICE.start_watcher()
        except Exception as exc:
            logger.error("Could not start watcher: %s", exc)
            _reply_long(chat_id, f"❌ شروع بررسی خودکار ناموفق بود: {exc}")
            return
        _reply_long(
            chat_id,
            "▶️ بررسی خودکار روشن شد." if started else "بررسی خودکار از قبل روشن است.",
        )
        return

    if command == "/stop_watch":
        stopped = SERVICE.stop_watcher()
        if stopped:
            text = "⏸ بررسی خودکار خاموش شد."
        elif SERVICE.watcher_running():
            text = "⏳ توقف بررسی خودکار هنوز کامل نشده است."
        else:
            text = "بررسی خودکار خاموش است."
        _reply_long(chat_id, text)
        return

    if command == "/reset":
        state.reset_state()
        _reply_long(chat_id, "♻️ وضعیت پاک شد؛ دوره جدید شروع می‌شود.")
        return

    if command == "/refresh":
        _reply_long(chat_id, "⏳ در حال به‌روزرسانی فهرست سلف‌ها…")
        WORKERS.submit(_refresh_job, chat_id)
        return

    if command == "/test":
        ok = notify.send_telegram("پیام آزمایشی از ربات بررسی برنامه غذا ✅")
        _reply_long(
            chat_id,
            "✅ پیام آزمایشی ارسال شد." if ok else "❌ ارسال ناموفق بود.",
        )
        return

    _reply_long(chat_id, "دستور ناشناخته. /help را بزنید.")

def _handle_update(update):
    services = _panel_services()

    poll_answer = update.get("poll_answer")
    if poll_answer:
        services.record_poll_answer(poll_answer)
        return

    cb = update.get("callback_query")
    if cb:
        sender = cb.get("from") or {}
        user_id = sender.get("id")
        msg = cb.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        message_id = msg.get("message_id")
        data = cb.get("data") or ""
        if user_id is None or services.is_user_blocked(user_id):
            telegram_api.answer_callback_query(cb["id"])
            return
        services.handle_selfs_callback(
            cb["id"], user_id, chat_id, message_id, data, state.load_selfs() or []
        )
        return

    message = update.get("message") or {}
    chat = message.get("chat") or {}
    sender = message.get("from") or {}
    chat_id = chat.get("id")
    user_id = sender.get("id")
    text = (message.get("text") or "").strip()
    if chat_id is None or user_id is None or not text:
        return

    if _is_owner(user_id):
        services.ensure_owner_user(sender)
        handle_command(chat_id, text)
        return

    status, reply_text = services.authorize_or_redeem(sender, text)
    if status == "blocked":
        return
    if status == "already_started":
        _reply(chat_id, reply_text)
        return
    if status == "new_start":
        telegram_api.send_sticker(chat_id, "CAACAgQAAxkBAAEI57JrEeEeb-7wFawRc_wY6NzbAAEWau4AAvsRAAID-xlQ6YnX7Z9-NMA9BA")
        _reply(chat_id, reply_text)
        return
    if status == "uninvited_prompt":
        telegram_api.send_sticker(chat_id, "CAACAgQAAxkBAAEI5_hrEeQDvefPqytFCZW5tHh_i3PrZQACxhIAAljRiFHV7GnXl44DiD0E")
        _reply(chat_id, reply_text)
        return
    if status == "prompt":
        _reply(chat_id, reply_text)
        return
    if status == "error":
        _reply(chat_id, reply_text)
        return
    if status == "redeemed":
        _reply(chat_id, reply_text)
        _send_selfs_picker(chat_id, user_id)
        return

    # Active invited user
    handle_user_command(chat_id, user_id, text)

def process_update(update):
    """Handle one Telegram update. Non-owner updates are ignored silently."""
    if not SEEN_UPDATES.first_seen(update.get("update_id")):
        logger.info("Ignoring duplicate update %s", update.get("update_id"))
        return

    _handle_update(update)


def _last_ok_age_seconds():
    """Seconds since the last non-error cycle, or None when unknown."""
    try:
        mtime = state.last_ok_file().stat().st_mtime
    except OSError:
        return None
    return max(0.0, time.time() - mtime)


def _health_status():
    """
    Return (http_status, payload) for /healthz.

    Healthy only when the watcher is doing its job and the last non-error
    cycle is recent enough. A deliberately stopped watcher is not a failure;
    a process that never started one (e.g. a bare test server) is not gated on
    watcher freshness.
    """
    watcher_running = SERVICE.watcher_running()
    watcher_expected = SERVICE.watcher_expected()
    watcher_stopped = SERVICE.watcher_deliberately_stopped()
    watcher_ok = watcher_running or watcher_stopped or not watcher_expected

    last_ok_age = _last_ok_age_seconds()
    try:
        max_age = config.health_max_last_ok_age()
    except config.ConfigError:
        max_age = 604800.0

    if watcher_expected:
        last_ok_ok = last_ok_age is not None and last_ok_age <= max_age
    else:
        last_ok_ok = True

    shutting_down = _SHUTDOWN.is_set()
    healthy = bool(watcher_ok and last_ok_ok and not shutting_down)

    payload = {
        "ok": healthy,
        "watcher_running": watcher_running,
        "last_ok_age_seconds": last_ok_age,
        "webhook_registered": _WEBHOOK_REGISTERED.is_set(),
        "shutdown": shutting_down,
    }
    return (200 if healthy else 503), payload


def _safe_process(update):
    try:
        _handle_update(update)
    except Exception as exc:
        logger.exception("Update processing failed: %s", exc)


def register_webhook():
    """Point Telegram at this service. Returns the public URL or None."""
    url = config.webhook_url()
    if not url:
        logger.warning(
            "WEBHOOK_BASE_URL is not set; skipping webhook registration"
        )
        return None

    secret = config.webhook_secret()
    telegram_api.set_webhook(url, secret_token=secret)
    _WEBHOOK_REGISTERED.set()
    logger.info("Webhook registered at %s", url)

    try:
        # Default menu: user-facing commands only.
        telegram_api.set_my_commands(USER_COMMANDS)
        if config.owner_id():
            # Owner chat: full operational menu.
            telegram_api.set_my_commands(
                COMMANDS,
                scope={"type": "chat", "chat_id": config.owner_id()},
            )
    except Exception as exc:
        logger.warning("Could not set command menu: %s", exc)

    return url


def register_webhook_with_retry(stop_event):
    """
    Register the webhook, retrying while Telegram or the proxy is unavailable.

    Runs in a background thread so a slow/unreachable Telegram does not delay
    the HTTP server or the watcher. Stops as soon as registration succeeds or
    shutdown is requested.
    """
    delay = WEBHOOK_RETRY_SECONDS
    while not stop_event.is_set():
        try:
            register_webhook()
            return
        except telegram_api.TelegramRateLimitError as exc:
            wait = exc.retry_after or delay
            logger.warning("Webhook registration rate limited; retry in %.0fs", wait)
        except Exception as exc:
            wait = delay
            logger.warning(
                "Webhook registration failed (%s); retry in %.0fs", exc, wait
            )

        if stop_event.wait(timeout=wait):
            return
        delay = min(delay * 2, WEBHOOK_RETRY_MAX_SECONDS)

_RUNTIME_STARTED = False
_RUNTIME_LOCK = threading.Lock()


def startup_bot_runtime():
    """Start watcher and webhook registration once inside the WSGI process."""
    global _RUNTIME_STARTED
    with _RUNTIME_LOCK:
        if _RUNTIME_STARTED:
            return
        telegram_api.install_token_redaction_filter()
        state.prepare_data_dir()
        state.acquire_instance_lock()

        services = _panel_services()
        notify.set_subscribers_getter(services.get_subscribed_chat_ids)
        # A 403 from Telegram means the user blocked the bot: mark them so the
        # panel reflects reality and future fan-out skips them.
        notify.set_delivery_error_handler(services.mark_user_unreachable)

        for warning in config.validate_webhook_config():
            logger.warning("%s", warning)

        # Do not block worker boot on Telegram reachability: with a slow or
        # broken proxy the retries can exceed gunicorn's boot timeout.
        threading.Thread(
            target=_log_bot_identity,
            daemon=True,
            name="getme-check",
        ).start()

        try:
            SERVICE.start_watcher()
        except Exception as exc:
            # A missing dining credential must not take the panel down; the
            # owner can fix it and start the watcher from /start_watch.
            logger.error("Could not start watcher: %s", exc)
        threading.Thread(
            target=register_webhook_with_retry,
            args=(_SHUTDOWN,),
            daemon=True,
            name="webhook-registrar",
        ).start()
        _RUNTIME_STARTED = True


def _log_bot_identity():
    """Log the bot username once Telegram is reachable (best effort)."""
    try:
        me = telegram_api.get_me()
        logger.info("Bot @%s ready", me.get("username"))
    except Exception as exc:
        logger.warning("Initial getMe check failed (%s); continuing", exc)


_SHUTDOWN_DONE = False
_SHUTDOWN_DONE_LOCK = threading.Lock()


def shutdown_bot_runtime():
    """Idempotent graceful shutdown (called from atexit and SIGTERM)."""
    global _SHUTDOWN_DONE
    with _SHUTDOWN_DONE_LOCK:
        if _SHUTDOWN_DONE:
            return
        _SHUTDOWN_DONE = True
    _SHUTDOWN.set()
    SERVICE.stop_watcher()
    WORKERS.join(timeout=15.0)
    telegram_api.close_sessions()
    state.release_instance_lock()

def main():
    """
    Local entry point.

    Production runs ``panel_project.wsgi`` under gunicorn (see Dockerfile).
    This helper boots the same Django application (panel + webhook + healthz)
    with Django's threaded development server for local runs.
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stdout,
        force=True,
    )
    # basicConfig(force=True) replaces the handlers, so re-attach the token
    # redaction filter to the freshly configured ones.
    telegram_api.install_token_redaction_filter()

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "panel_project.settings")
    import django

    django.setup()

    from django.core.management import execute_from_command_line

    bind = f"{config.webhook_host()}:{config.webhook_port()}"
    logger.info("Applying database migrations")
    execute_from_command_line(["bot.py", "migrate", "--noinput"])
    logger.info("Starting panel + webhook on %s (runserver --noreload)", bind)
    execute_from_command_line(["bot.py", "runserver", bind, "--noreload"])
    return 0


if __name__ == "__main__":
    sys.exit(main())

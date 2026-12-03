"""
watcher.py

Weekly polling loop, controllable at runtime.

The loop keeps its scheduling state in memory; ``start``/``stop`` let a
front-end (the Telegram bot) pause and resume it without restarting the
process or racing on state.json.
"""

import logging
import random
import threading
import time

import config
import cycle
import notify
import state
from dining_auth import get_selfs
from timeutil import now_tehran


logger = logging.getLogger("foodPlanChecker.watcher")


JITTER_SECONDS = 5.0
BACKOFF_INITIAL = 30.0
BACKOFF_MAX = 300.0
ERROR_NOTIFY_THRESHOLD = 10
ERROR_NOTIFY_INTERVAL_SECONDS = 3600.0
# How long start() waits for a previous thread that is still stopping.
START_JOIN_TIMEOUT = 5.0
# Used only when POLL_INTERVAL is invalid at runtime.
DEFAULT_POLL_INTERVAL = 30.0


def poll_interval():
    """Return POLL_INTERVAL, falling back to the default when it is invalid."""
    try:
        return config.poll_interval()
    except config.ConfigError as exc:
        logger.error(
            "Invalid POLL_INTERVAL (%s); using %.0fs", exc, DEFAULT_POLL_INTERVAL
        )
        return DEFAULT_POLL_INTERVAL


def backoff_seconds(backoff):
    return min(
        backoff * 2 if backoff else BACKOFF_INITIAL,
        BACKOFF_MAX,
    )


class Watcher:
    """Weekly polling loop, controllable at runtime."""

    def __init__(self, auth):
        self.auth = auth
        self._stop = threading.Event()
        self._thread = None
        # Guards start()/stop() against each other. Never held while joining
        # the watcher thread, so a concurrent start() can wait cleanly.
        self._lifecycle_lock = threading.Lock()
        self.last_outcome = None
        self.last_cycle_at = None
        self._consecutive_errors = 0
        self._error_notified = False
        self._last_error_notify = 0.0
        self._backoff = 0.0
        self._self_index = 0
        self._selfs = None

    # -- lifecycle -----------------------------------------------------
    def is_running(self):
        thread = self._thread
        return thread is not None and thread.is_alive()

    def start(self):
        """
        Start the loop.

        Returns False when it is already running, or when a previous thread is
        still stopping after START_JOIN_TIMEOUT (it is never restarted with a
        cleared stop flag underneath it).
        """
        with self._lifecycle_lock:
            thread = self._thread
            if thread is not None and thread.is_alive():
                if not self._stop.is_set():
                    return False

                # A previous stop() timed out; give that thread a moment to
                # unwind before deciding whether it is safe to restart.
                thread.join(timeout=START_JOIN_TIMEOUT)
                if thread.is_alive():
                    logger.warning(
                        "Watcher thread is still stopping; refusing to start"
                    )
                    return False

            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run,
                name="food-watcher",
                daemon=True,
            )
            self._thread.start()

        logger.info("Watcher started")
        return True

    def stop(self, timeout=10.0):
        """
        Request a stop and wait for the thread.

        Returns True only when the thread has actually exited. Returns False
        when it was not running, or when it is still alive after ``timeout``.
        """
        with self._lifecycle_lock:
            thread = self._thread
            if thread is None or not thread.is_alive():
                return False
            self._stop.set()

        thread.join(timeout=timeout)

        if thread.is_alive():
            logger.error("Watcher did not stop within %.1fs", timeout)
            return False

        logger.info("Watcher stopped")
        return True

    def _sleep(self, seconds):
        """Sleep that wakes up early when stop() is requested."""
        self._stop.wait(timeout=max(0.0, seconds))

    def _sleep_until(self, target):
        seconds = (target - now_tehran()).total_seconds()
        if seconds > 0:
            self._sleep(seconds)

    # -- state helpers -------------------------------------------------
    # The module-level helpers take their own lock, so these stay safe when
    # the bot's command workers touch state.json at the same time.
    def _load_state(self):
        return state.load_state()

    def _save_state(self, state_data):
        state.save_state(state_data)

    # -- main loop -----------------------------------------------------
    def _run(self):
        while not self._stop.is_set():
            try:
                self._iterate()
            except Exception as exc:  # never let the thread die
                logger.exception("Watcher iteration failed: %s", exc)
                self._sleep(poll_interval())

    def _iterate(self):
        target = None
        now = now_tehran()
        current_start, next_start = cycle.cycle_bounds(now)
        cycle_key = current_start.date().isoformat()

        # Reload state every cycle so --reset-state works without a restart.
        state_data = self._load_state()
        if state_data.get("cycle") != cycle_key:
            state_data = {"cycle": cycle_key, "selfs": {}}
            self._save_state(state_data)
            self._self_index = 0
            logger.info("New weekly cycle: %s", cycle_key)

        # Reload the cached dining halls so --refresh-selfs works live.
        cached = state.load_selfs()
        if cached:
            self._selfs = cached

        if not self._selfs:
            started = time.monotonic()
            try:
                self._selfs = get_selfs(self.auth)
            except Exception as exc:
                detail = f"dining hall list: {exc}"
                cycle._log_cycle(cycle.Result.ERROR, started, detail)
                outcome = cycle.CycleOutcome(cycle.Result.ERROR, True, detail)
            else:
                # Start checking on the next iteration.
                return
        else:
            # Skip dining halls already notified in this cycle.
            pending = [
                item for item in self._selfs
                if item["id"] not in state_data.get("selfs", {})
            ]

            if not pending:
                logger.info(
                    "All dining halls done for %s; sleeping until %s",
                    cycle_key,
                    next_start.isoformat(),
                )
                self._sleep_until(next_start)
                return

            target = pending[self._self_index % len(pending)]
            self._self_index += 1
            outcome = cycle.run_cycle(self.auth, target["id"])

        self._handle_outcome(
            outcome, target, state_data, cycle_key, next_start
        )

    def _handle_outcome(self, outcome, target, state_data, cycle_key, next_start):
        result = outcome.result
        self.last_outcome = outcome
        self.last_cycle_at = now_tehran()

        if result is cycle.Result.ERROR:
            self._consecutive_errors += 1

            if self._consecutive_errors >= ERROR_NOTIFY_THRESHOLD:
                now_mono = time.monotonic()
                if (
                    not self._error_notified
                    or now_mono - self._last_error_notify
                    >= ERROR_NOTIFY_INTERVAL_SECONDS
                ):
                    notify.broadcast(
                        "خطا در بررسی برنامه غذا",
                        (
                            f"{self._consecutive_errors} بار خطای پشت هم.\n"
                            f"آخرین خطا: {outcome.detail or 'نامشخص'}"
                        ),
                        priority=3,
                        tags=["warning"],
                    )
                    self._error_notified = True
                    self._last_error_notify = now_mono

            if outcome.transient:
                self._backoff = backoff_seconds(self._backoff)
                sleep_for = self._backoff
            else:
                sleep_for = poll_interval()
        else:
            state.touch_last_ok()

            if self._error_notified:
                notify.broadcast(
                    "بررسی برنامه غذا دوباره کار می‌کند",
                    "ارتباط با سامانه برقرار شد.",
                    priority=3,
                    tags=["white_check_mark"],
                )
                self._error_notified = False

            self._consecutive_errors = 0
            self._backoff = 0.0
            sleep_for = poll_interval()

        if result is cycle.Result.PUBLISHED and target is not None:
            sent_at = now_tehran()
            channels = notify.announce_published(
                target["name"], sent_at, self_id=target["id"]
            )

            # Only the delivery channels matter here; the dict also carries
            # integer counters (telegram_targeted / telegram_delivered).
            failed = [
                name
                for name in ("ntfy", "telegram")
                if not channels.get(name)
            ]
            if failed:
                logger.warning(
                    "Published notification for %s failed on: %s",
                    target["name"],
                    ", ".join(failed),
                )

            no_subscribers_and_no_ntfy = (
                channels.get("telegram_targeted", 0) == 0
                and not config.ntfy_configured()
            )

            if (
                channels.get("ntfy")
                or channels.get("telegram")
                or no_subscribers_and_no_ntfy
            ):
                state_data.setdefault("selfs", {})[target["id"]] = {
                    "name": target["name"],
                    "notified_at": sent_at.isoformat(),
                }
                self._save_state(state_data)
            else:
                # No channel accepted the message: keep the hall pending so
                # the next poll retries the announcement.
                logger.warning(
                    "No channel delivered the published notification for %s; "
                    "leaving it pending for the next poll",
                    target["name"],
                )

            remaining = [
                item for item in self._selfs
                if item["id"] not in state_data.get("selfs", {})
            ]
            if not remaining:
                logger.info(
                    "All dining halls done for %s; sleeping until %s",
                    cycle_key,
                    next_start.isoformat(),
                )
                self._sleep_until(next_start)
                return

        sleep_for = max(
            1.0,
            sleep_for + random.uniform(-JITTER_SECONDS, JITTER_SECONDS),
        )
        logger.debug("sleeping %.1fs", sleep_for)
        self._sleep(sleep_for)

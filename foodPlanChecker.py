"""
foodPlanChecker.py

CLI entry point for the Sharif food-plan checker.

Polls the dining reservation page and reports whether next week's lunch plan
has been published. Default mode is a long-lived polling loop; ``--once`` is
the legacy single-shot CLI, which prints exactly True or False to stdout.

The implementation lives in:

    config.py        environment access (the only place dotenv is loaded)
    timeutil.py      Tehran time and Jalali formatting
    cycle.py         weekly cycle bounds and one check cycle
    parser.py        lunch-grid parsing
    state.py         DATA_DIR, instance lock and JSON file IO
    dining_auth.py   login/session and reservation-page requests
    watcher.py       the polling loop
    notify.py        ntfy + Telegram delivery

Install dependencies:
    pip install -r requirements.txt
"""

import argparse
import logging
import signal
import sys
import time

import config
import cycle
import dining_auth
import notify
import parser
import state
import timeutil
import watcher


logger = logging.getLogger("foodPlanChecker")


# Public re-exports: the implementation moved into the modules above, but
# these names keep ``import foodPlanChecker`` usable as the old API.
Result = cycle.Result
RESULT_LABELS = cycle.RESULT_LABELS
CycleOutcome = cycle.CycleOutcome
run_cycle = cycle.run_cycle
cycle_bounds = cycle.cycle_bounds
Watcher = watcher.Watcher
DiningAuth = dining_auth.DiningAuth
get_selfs = dining_auth.get_selfs
has_lunch = parser.has_lunch
TEHRAN_TZ = timeutil.TEHRAN_TZ
format_jalali_datetime = timeutil.format_jalali_datetime

# Pure helpers kept under their old private names for callers that imported
# them from this module.
_cycle_bounds = cycle.cycle_bounds
_clean_self_name = state.clean_self_name
_format_jalali_datetime = timeutil.format_jalali_datetime
_gregorian_to_jalali = timeutil.gregorian_to_jalali


def _configure_logging(stream):
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=stream,
        force=True,
    )
    # basicConfig(force=True) replaces the handlers, so re-attach the token
    # redaction filter to the freshly configured ones.
    import telegram_api

    telegram_api.install_token_redaction_filter()


def _install_sigterm_handler():
    """
    Turn SIGTERM into a graceful stop.

    In a container this process is PID 1, and the kernel ignores signals
    that have no handler for PID 1, so ``docker stop`` would otherwise wait
    for its timeout and then SIGKILL the process.
    """

    def _handler(signum, frame):
        raise KeyboardInterrupt

    try:
        signal.signal(signal.SIGTERM, _handler)
    except ValueError:
        # Not the main thread (e.g. under a test runner): nothing to install.
        pass


def run_loop(auth):
    """Run the weekly loop in the foreground until interrupted."""
    _install_sigterm_handler()
    watcher_thread = watcher.Watcher(auth)
    watcher_thread.start()
    try:
        while watcher_thread.is_running():
            time.sleep(1)
    except KeyboardInterrupt:
        watcher_thread.stop()
    finally:
        import telegram_api

        telegram_api.close_sessions()
        state.release_instance_lock()


def _parse_args(argv=None):
    arg_parser = argparse.ArgumentParser(
        description=(
            "Check whether next week's lunch plan is published for every "
            "dining hall. Default mode follows the Monday 21:00 Tehran "
            "weekly schedule."
        )
    )
    arg_parser.add_argument(
        "--once",
        action="store_true",
        help=(
            "Check every dining hall once, print True only if all are "
            "published, and exit."
        ),
    )
    arg_parser.add_argument(
        "--reset-state",
        action="store_true",
        help="Clear the notification state and exit.",
    )
    arg_parser.add_argument(
        "--refresh-selfs",
        action="store_true",
        help="Fetch and cache the dining hall list, then exit.",
    )
    arg_parser.add_argument(
        "--test-notify",
        action="store_true",
        help="Send a test notification and exit.",
    )
    return arg_parser.parse_args(argv)


def main(argv=None):
    args = _parse_args(argv)

    # Logging must exist before the data dir is prepared so warnings appear.
    _configure_logging(
        sys.stderr if (args.once or args.reset_state
                       or args.refresh_selfs or args.test_notify)
        else sys.stdout
    )
    state.prepare_data_dir()

    # Validate the numeric/boolean settings this process uses so a typo fails
    # with a clear message instead of mid-cycle.
    try:
        config.poll_interval()
        config.debug_dump()
    except config.ConfigError as exc:
        logger.error("Configuration error: %s", exc)
        return 1

    if args.reset_state:
        try:
            state.reset_state()
        except OSError:
            return 1
        return 0

    if args.refresh_selfs:
        try:
            auth = dining_auth.DiningAuth()
            selfs = dining_auth.get_selfs(auth, refresh=True)
        except Exception as exc:
            logger.error("Could not refresh dining halls: %s", exc)
            return 1
        print(f"Saved {len(selfs)} dining halls to {state.self_file()}")
        return 0

    if args.test_notify:
        ok = notify.send(
            "پیام آزمایشی",
            "این یک پیام آزمایشی از برنامه بررسی برنامه غذای هفته بعد است.",
            priority=3,
            tags=["test_tube"],
        )
        return 0 if ok else 1

    if args.once:
        # Keep stdout machine-readable: logging goes to stderr.
        try:
            auth = dining_auth.DiningAuth()
            selfs = dining_auth.get_selfs(auth)
        except Exception as exc:
            logger.error("Startup failed: %s", exc)
            print("False")
            return 1

        all_published = True
        had_error = False

        for item in selfs:
            outcome = cycle.run_cycle(auth, item["id"])
            if outcome.result is cycle.Result.NOT_PUBLISHED:
                all_published = False
            elif outcome.result is cycle.Result.ERROR:
                all_published = False
                had_error = True

        print("True" if all_published else "False")
        return 1 if had_error else 0

    # Only one long-running instance may own DATA_DIR: a second one would
    # race on state.json and check the same halls twice. Short-lived CLI
    # commands (--reset-state, --once, ...) intentionally skip this guard.
    try:
        state.acquire_instance_lock()
    except RuntimeError as exc:
        logger.error("%s", exc)
        return 1

    try:
        auth = dining_auth.DiningAuth()
    except Exception as exc:
        logger.error("Startup failed: %s", exc)
        return 1

    run_loop(auth)
    return 0


if __name__ == "__main__":
    sys.exit(main())

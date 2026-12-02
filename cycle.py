"""
cycle.py

Weekly cycle boundaries and one check cycle for one dining hall.
"""

import logging
import time
from datetime import datetime, time as datetime_time, timedelta
from enum import Enum
from typing import NamedTuple

import requests

import config
import dining_auth
import state
from parser import has_lunch
from timeutil import TEHRAN_TZ


logger = logging.getLogger("foodPlanChecker.cycle")


# The weekly cycle starts Monday 21:00 Tehran time.
CYCLE_START_HOUR = 21


class Result(Enum):
    PUBLISHED = "PUBLISHED"
    NOT_PUBLISHED = "NOT_PUBLISHED"
    ERROR = "ERROR"


RESULT_LABELS = {
    Result.PUBLISHED: "TRUE",
    Result.NOT_PUBLISHED: "FALSE",
    Result.ERROR: "ERROR",
}


class CycleOutcome(NamedTuple):
    result: Result
    transient: bool = False
    detail: str = ""


def cycle_bounds(now):
    """
    Return (current_start, next_start) for the Monday 21:00 Tehran cycle.

    current_start is the most recent Monday 21:00 at or before now.
    """
    monday = now.date() - timedelta(days=now.weekday())
    this_monday = datetime.combine(
        monday,
        datetime_time(CYCLE_START_HOUR, 0),
        tzinfo=TEHRAN_TZ,
    )
    if now >= this_monday:
        return this_monday, this_monday + timedelta(days=7)
    return this_monday - timedelta(days=7), this_monday


def _log_cycle(result, started, detail=None):
    duration = time.monotonic() - started
    label = RESULT_LABELS[result]

    if result is Result.ERROR:
        logger.error(
            "cycle result=%s duration=%.2fs error=%s",
            label,
            duration,
            detail or "unknown",
        )
    else:
        logger.info(
            "cycle result=%s duration=%.2fs",
            label,
            duration,
        )


def run_cycle(auth, self_id=None):
    """Run one check for one dining hall. Returns a CycleOutcome; never raises."""
    started = time.monotonic()
    prefix = f"self={self_id}: " if self_id is not None else ""

    try:
        html = dining_auth.load_next_week(auth, self_id)

        try:
            published = has_lunch(html)
        except Exception:
            if config.debug_dump():
                state.write_debug_dump(html)
            raise

        result = Result.PUBLISHED if published else Result.NOT_PUBLISHED
        _log_cycle(result, started)
        return CycleOutcome(result)

    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else None
        transient = status is not None and (status >= 500 or status == 429)
        detail = f"{prefix}HTTP {status}"
        _log_cycle(Result.ERROR, started, detail)
        return CycleOutcome(Result.ERROR, transient, detail)

    except requests.RequestException as exc:
        detail = f"{prefix}{exc}"
        _log_cycle(Result.ERROR, started, detail)
        return CycleOutcome(Result.ERROR, True, detail)

    except Exception as exc:
        detail = f"{prefix}{exc}"
        _log_cycle(Result.ERROR, started, detail)
        return CycleOutcome(Result.ERROR, False, detail)

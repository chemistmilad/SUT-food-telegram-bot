"""
timeutil.py

Tehran time and Jalali (Solar Hijri) calendar helpers.

Tehran is treated as a fixed UTC+03:30 offset: Iran no longer observes DST.
"""

from datetime import datetime, timedelta, timezone


TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))

PERSIAN_MONTHS = (
    "فروردین",
    "اردیبهشت",
    "خرداد",
    "تیر",
    "مرداد",
    "شهریور",
    "مهر",
    "آبان",
    "آذر",
    "دی",
    "بهمن",
    "اسفند",
)


def now_tehran():
    """Return the current time in Tehran."""
    return datetime.now(TEHRAN_TZ)


def gregorian_to_jalali(gy, gm, gd):
    """Convert a Gregorian date to the Jalali (Solar Hijri) calendar."""
    g_d_m = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    gy2 = gy + 1 if gm > 2 else gy
    days = (
        355666
        + (365 * gy)
        + ((gy2 + 3) // 4)
        - ((gy2 + 99) // 100)
        + ((gy2 + 399) // 400)
        + gd
        + g_d_m[gm - 1]
    )
    jy = -1595 + (33 * (days // 12053))
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        jm = 1 + (days // 31)
        jd = 1 + (days % 31)
    else:
        jm = 7 + ((days - 186) // 30)
        jd = 1 + ((days - 186) % 30)
    return jy, jm, jd


def format_jalali_datetime(dt):
    """Format a Tehran datetime like '16 آذر - 22:30'."""
    _, jm, jd = gregorian_to_jalali(dt.year, dt.month, dt.day)
    return f"{jd} {PERSIAN_MONTHS[jm - 1]} - {dt.strftime('%H:%M')}"

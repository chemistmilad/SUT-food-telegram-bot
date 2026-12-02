"""Regression tests: existing checker rules and notification fan-out."""

import logging
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest

import foodPlanChecker as checker
import notify


def test_jalali_format():
    dt = datetime(2026, 12, 7, 22, 30, tzinfo=checker.TEHRAN_TZ)
    assert checker._format_jalali_datetime(dt) == "16 آذر - 22:30"


def test_jalali_new_year():
    dt = datetime(2026, 3, 21, 0, 5, tzinfo=checker.TEHRAN_TZ)
    assert checker._format_jalali_datetime(dt) == "1 فروردین - 00:05"


def test_cycle_bounds_monday_2100():
    before = datetime(2026, 12, 7, 20, 59, tzinfo=checker.TEHRAN_TZ)
    start, nxt = checker._cycle_bounds(before)
    assert start.isoformat() == "2026-11-30T21:00:00+03:30"
    assert nxt.isoformat() == "2026-12-07T21:00:00+03:30"

    after = datetime(2026, 12, 7, 21, 0, tzinfo=checker.TEHRAN_TZ)
    start, nxt = checker._cycle_bounds(after)
    assert start.isoformat() == "2026-12-07T21:00:00+03:30"
    assert nxt.isoformat() == "2026-12-14T21:00:00+03:30"


def test_dining_hall_name_cleaning_preserves_zwnj():
    assert checker._clean_self_name("کلانا - 24") == "کلانا"
    assert checker._clean_self_name("فست\u200cفود شریف - 22") == "فست\u200cفود شریف"
    assert checker._clean_self_name("رستوران آزاد (سالن لاله) - null") == (
        "رستوران آزاد (سالن لاله)"
    )


def test_has_lunch_detects_food():
    html = (
        "<table><tr><td>روز</td><td>ناهار</td></tr>"
        "<tr><td>شنبه 1405/09/07</td>"
        "<td><input type='checkbox' foodid='117' name='userWeekReserves[0].selected'>"
        "<label>خوراک فلافل</label></td></tr></table>"
    )
    assert checker.has_lunch(html) is True


def test_has_lunch_empty_cells():
    html = (
        "<table><tr><td>روز</td><td>ناهار</td></tr>"
        "<tr><td>شنبه 1405/09/07</td><td></td></tr></table>"
    )
    assert checker.has_lunch(html) is False


def test_has_lunch_ignores_price_tooltip():
    html = (
        "<table><tr><td>روز</td><td>ناهار</td></tr>"
        "<tr><td>شنبه 1405/09/07</td>"
        "<td><div class='xstooltip'>250000 ریال</div></td></tr></table>"
    )
    assert checker.has_lunch(html) is False


def test_announce_published_fans_out(clean_env):
    clean_env.setenv("NTFY_URL", "https://ntfy.test")
    clean_env.setenv("NTFY_TOPIC", "food")
    clean_env.setenv("TELEGRAM_BOT_TOKEN", "123:T")
    clean_env.setenv("TELEGRAM_OWNER_ID", "777")

    sent_at = datetime(2026, 12, 7, 22, 30, tzinfo=checker.TEHRAN_TZ)

    with patch.object(notify, "send", return_value=True) as ntfy_send, \
         patch.object(notify, "send_telegram", return_value=True) as tg_send:
        result = notify.announce_published("کلانا", sent_at)

    assert result == {"ntfy": True, "telegram": True}
    title = 'برنامه هفته بعد "کلانا" بارگذاری شد!'
    ntfy_send.assert_called_once_with(
        title, "16 آذر - 22:30", priority=5, tags=["fork_and_knife"]
    )
    tg_send.assert_called_once_with(f"{title}\n16 آذر - 22:30")


def test_send_telegram_uses_central_client(clean_env, monkeypatch):
    clean_env.setenv("TELEGRAM_BOT_TOKEN", "123:T")
    clean_env.setenv("TELEGRAM_OWNER_ID", "777")

    import telegram_api

    calls = []
    monkeypatch.setattr(
        telegram_api, "send_message",
        lambda chat_id, text: calls.append((chat_id, text)),
    )
    assert notify.send_telegram("hi") is True
    assert calls == [("777", "hi")]


def test_send_telegram_without_config_is_false(clean_env):
    assert notify.send_telegram("hi") is False


def test_send_telegram_swallows_errors(clean_env, monkeypatch):
    clean_env.setenv("TELEGRAM_BOT_TOKEN", "123:T")
    clean_env.setenv("TELEGRAM_OWNER_ID", "777")

    import telegram_api

    def boom(*a, **k):
        raise telegram_api.TelegramTransportError("proxy down")

    monkeypatch.setattr(telegram_api, "send_message", boom)
    assert notify.send_telegram("hi") is False


def test_ntfy_not_configured_returns_false(clean_env):
    assert notify.is_configured() is False
    assert notify.send("t", "m") is False


# -- Watcher._handle_outcome state gating ----------------------------------


def _watcher_for_outcome(monkeypatch):
    """Watcher with sleeping, last_ok and state persistence stubbed out."""
    watcher = checker.Watcher(auth=object())
    watcher._selfs = [{"id": "24", "name": "کلانا"}]
    monkeypatch.setattr(watcher, "_sleep", lambda seconds: None)
    monkeypatch.setattr(checker, "_touch_last_ok", lambda: None)
    saved = []
    monkeypatch.setattr(checker, "_save_state", lambda state: saved.append(state))
    return watcher, saved


def _next_start():
    return datetime(2026, 12, 14, 21, 0, tzinfo=checker.TEHRAN_TZ)


def _handle_published(watcher, state):
    watcher._handle_outcome(
        checker.CycleOutcome(checker.Result.PUBLISHED),
        watcher._selfs[0],
        state,
        "2026-12-07",
        _next_start(),
    )


def test_published_marks_hall_when_one_channel_succeeds(clean_env, monkeypatch):
    watcher, saved = _watcher_for_outcome(monkeypatch)
    monkeypatch.setattr(
        notify,
        "announce_published",
        lambda name, sent_at: {"ntfy": True, "telegram": False},
    )
    state = {"cycle": "2026-12-07", "selfs": {}}

    _handle_published(watcher, state)

    assert state["selfs"]["24"]["name"] == "کلانا"
    assert "notified_at" in state["selfs"]["24"]
    assert len(saved) == 1


def test_published_stays_pending_when_all_channels_fail(
    clean_env, monkeypatch, caplog
):
    watcher, saved = _watcher_for_outcome(monkeypatch)
    monkeypatch.setattr(
        notify,
        "announce_published",
        lambda name, sent_at: {"ntfy": False, "telegram": False},
    )
    state = {"cycle": "2026-12-07", "selfs": {}}

    with caplog.at_level(logging.WARNING, logger="foodPlanChecker"):
        _handle_published(watcher, state)

    # Nothing was delivered, so the hall must remain pending for a retry.
    assert state["selfs"] == {}
    assert saved == []
    messages = " ".join(record.getMessage() for record in caplog.records)
    assert "ntfy" in messages
    assert "telegram" in messages


def test_published_logs_partial_channel_failure(clean_env, monkeypatch, caplog):
    watcher, _saved = _watcher_for_outcome(monkeypatch)
    monkeypatch.setattr(
        notify,
        "announce_published",
        lambda name, sent_at: {"ntfy": False, "telegram": True},
    )
    state = {"cycle": "2026-12-07", "selfs": {}}

    with caplog.at_level(logging.WARNING, logger="foodPlanChecker"):
        _handle_published(watcher, state)

    assert "24" in state["selfs"]
    messages = " ".join(record.getMessage() for record in caplog.records)
    assert "ntfy" in messages



def test_ntfy_send_uses_base_url_plus_topic(clean_env, monkeypatch):
    """NTFY_URL is a base URL; the topic is appended, never duplicated."""
    clean_env.setenv("NTFY_URL", "https://ntfy.sh")
    clean_env.setenv("NTFY_TOPIC", "food-plan")

    urls = []

    class _Response:
        status_code = 200

    def fake_post(url, **kwargs):
        urls.append(url)
        return _Response()

    monkeypatch.setattr(notify.requests, "post", fake_post)

    assert notify.send("t", "m") is True
    assert urls == ["https://ntfy.sh/food-plan"]


# -- notify.broadcast ------------------------------------------------------


def test_broadcast_fans_out_to_every_channel(clean_env, monkeypatch):
    calls = []

    def fake_send(title, body, priority="default", tags=None):
        calls.append(("ntfy", title, body, priority, tags))
        return True

    def fake_send_telegram(text):
        calls.append(("telegram", text))
        return True

    monkeypatch.setattr(notify, "send", fake_send)
    monkeypatch.setattr(notify, "send_telegram", fake_send_telegram)

    result = notify.broadcast("عنوان", "متن", priority=4, tags=["warning"])

    assert result == {"ntfy": True, "telegram": True}
    assert calls == [
        ("ntfy", "عنوان", "متن", 4, ["warning"]),
        ("telegram", "عنوان\nمتن"),
    ]


def test_broadcast_logs_failed_channels(clean_env, monkeypatch, caplog):
    monkeypatch.setattr(notify, "send", lambda *a, **k: False)
    monkeypatch.setattr(notify, "send_telegram", lambda *a, **k: True)

    with caplog.at_level(logging.WARNING, logger="foodPlanChecker.notify"):
        result = notify.broadcast("عنوان", "متن")

    assert result == {"ntfy": False, "telegram": True}
    messages = " ".join(record.getMessage() for record in caplog.records)
    assert "ntfy" in messages
    assert "telegram" not in messages


def test_broadcast_reports_all_channels_failed(clean_env, monkeypatch):
    monkeypatch.setattr(notify, "send", lambda *a, **k: False)
    monkeypatch.setattr(notify, "send_telegram", lambda *a, **k: False)

    assert notify.broadcast("عنوان", "متن") == {
        "ntfy": False,
        "telegram": False,
    }


# -- error/recovery/login notifications go through broadcast ---------------


def test_repeated_errors_notification_uses_broadcast(clean_env, monkeypatch):
    watcher, _saved = _watcher_for_outcome(monkeypatch)
    sent = []
    monkeypatch.setattr(
        notify,
        "broadcast",
        lambda *a, **k: sent.append((a, k)) or {"ntfy": True, "telegram": True},
    )
    watcher._consecutive_errors = checker.ERROR_NOTIFY_THRESHOLD - 1

    watcher._handle_outcome(
        checker.CycleOutcome(checker.Result.ERROR, False, "boom"),
        None,
        {"cycle": "2026-12-07", "selfs": {}},
        "2026-12-07",
        _next_start(),
    )

    assert len(sent) == 1
    args, kwargs = sent[0]
    assert args[0] == "خطا در بررسی برنامه غذا"
    assert kwargs["priority"] == 3
    assert kwargs["tags"] == ["warning"]


def test_recovered_notification_uses_broadcast(clean_env, monkeypatch):
    watcher, _saved = _watcher_for_outcome(monkeypatch)
    sent = []
    monkeypatch.setattr(
        notify,
        "broadcast",
        lambda *a, **k: sent.append((a, k)) or {"ntfy": True, "telegram": True},
    )
    watcher._error_notified = True

    watcher._handle_outcome(
        checker.CycleOutcome(checker.Result.NOT_PUBLISHED),
        None,
        {"cycle": "2026-12-07", "selfs": {}},
        "2026-12-07",
        _next_start(),
    )

    assert len(sent) == 1
    args, kwargs = sent[0]
    assert args[0] == "بررسی برنامه غذا دوباره کار می‌کند"
    assert kwargs["tags"] == ["white_check_mark"]
    assert watcher._error_notified is False


def test_login_failure_notification_uses_broadcast(clean_env, monkeypatch):
    clean_env.setenv("DINING_USERNAME", "someone")
    clean_env.setenv("DINING_PASSWORD", "secret")

    sent = []
    monkeypatch.setattr(
        notify,
        "broadcast",
        lambda *a, **k: sent.append((a, k)) or {"ntfy": True, "telegram": True},
    )

    auth = checker.DiningAuth()
    auth._consecutive_login_failures = checker.LOGIN_MAX_FAILURES - 1

    def boom():
        raise RuntimeError("no csrf token")

    monkeypatch.setattr(auth, "get_csrf_token", boom)

    with pytest.raises(RuntimeError):
        auth.login()

    assert len(sent) == 1
    args, kwargs = sent[0]
    assert args[0] == "خطا در ورود به سامانه"
    assert kwargs["priority"] == 3
    assert kwargs["tags"] == ["warning"]


# -- spelling --------------------------------------------------------------


def test_persian_spelling_is_standardized():
    """Only 'بارگذاری' is allowed; the misspelling must not reappear."""
    wrong = "\u0628\u0627\u0631\u06af\u0632\u0627\u0631\u06cc"
    root = Path(checker.__file__).resolve().parent
    candidates = list(root.glob("*.py")) + [
        root / "README.md",
        root / ".env.example",
    ]
    offenders = [
        path.name
        for path in candidates
        if path.is_file() and wrong in path.read_text(encoding="utf-8")
    ]
    assert offenders == []

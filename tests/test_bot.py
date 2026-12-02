"""Tests for bot.py: webhook security, owner gating, dedupe, URL generation."""

import json
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

import bot
import config
import telegram_api


@pytest.fixture
def bot_env(clean_env):
    clean_env.setenv("TELEGRAM_BOT_TOKEN", "123:TOKEN")
    clean_env.setenv("TELEGRAM_OWNER_ID", "777")
    clean_env.setenv("TELEGRAM_WEBHOOK_SECRET", "swordfish")
    clean_env.setenv("NGROK_DOMAIN", "bot.ngrok-free.dev")
    clean_env.setenv("WEBHOOK_BASE_URL", "https://bot.ngrok-free.dev")
    return clean_env


@pytest.fixture
def replies(monkeypatch):
    """Capture replies instead of calling Telegram."""
    captured = []
    monkeypatch.setattr(bot, "_reply", lambda chat_id, text: captured.append((chat_id, text)))
    return captured


@pytest.fixture
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), bot.WebhookHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    time.sleep(0.05)
    yield httpd
    httpd.shutdown()
    httpd.server_close()


def _post(port, payload, secret=None, path=None, method="POST"):
    path = path or bot.WEBHOOK_PATH
    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data, method=method
    )
    req.add_header("Content-Type", "application/json")
    if secret:
        req.add_header("X-Telegram-Bot-Api-Secret-Token", secret)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def _get(port, path):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def _wait(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_healthz_ok(bot_env, server):
    assert _get(server.server_address[1], "/healthz") == 200


def test_unknown_get_is_404(bot_env, server):
    assert _get(server.server_address[1], "/nope") == 404


def test_wrong_path_is_404(bot_env, server):
    port = server.server_address[1]
    assert _post(port, {"update_id": 1}, secret="swordfish", path="/wrong") == 404


def test_missing_secret_is_403(bot_env, server):
    assert _post(server.server_address[1], {"update_id": 1}) == 403


def test_wrong_secret_is_403(bot_env, server):
    assert _post(server.server_address[1], {"update_id": 1}, secret="nope") == 403


def test_oversized_body_is_413(bot_env, server):
    port = server.server_address[1]
    big = {"update_id": 1, "pad": "x" * (bot.MAX_BODY_BYTES + 100)}
    assert _post(port, big, secret="swordfish") == 413


def test_empty_body_is_400(bot_env, server):
    port = server.server_address[1]
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{bot.WEBHOOK_PATH}", data=b"", method="POST"
    )
    req.add_header("X-Telegram-Bot-Api-Secret-Token", "swordfish")
    try:
        urllib.request.urlopen(req, timeout=5)
        status = 200
    except urllib.error.HTTPError as e:
        status = e.code
    assert status == 400


def test_unsupported_method_is_405(bot_env, server):
    port = server.server_address[1]
    assert _post(port, {"update_id": 1}, secret="swordfish", method="PUT") == 405


def test_valid_update_acknowledged_and_processed(bot_env, server, replies):
    port = server.server_address[1]
    update = {
        "update_id": 10,
        "message": {"chat": {"id": 777}, "from": {"id": 777}, "text": "/help"},
    }
    assert _post(port, update, secret="swordfish") == 200
    assert _wait(lambda: bool(replies))
    assert replies[0][0] == 777
    assert "دستورها" in replies[0][1]


def test_non_owner_ignored_over_http(bot_env, server, replies):
    port = server.server_address[1]
    update = {
        "update_id": 11,
        "message": {"chat": {"id": 555}, "from": {"id": 555}, "text": "/help"},
    }
    assert _post(port, update, secret="swordfish") == 200
    time.sleep(0.4)
    assert replies == []


def test_owner_gating_constant_time_helper(bot_env):
    assert bot._is_owner(777) is True
    assert bot._is_owner("777") is True
    assert bot._is_owner(778) is False
    assert bot._is_owner(None) is False


def test_owner_gating_without_owner_configured(clean_env):
    assert bot._is_owner(777) is False


def test_duplicate_update_processed_once(bot_env, replies):
    bot.SEEN_UPDATES = bot.SeenUpdates()
    update = {
        "update_id": 500,
        "message": {"chat": {"id": 777}, "from": {"id": 777}, "text": "/help"},
    }
    bot.process_update(dict(update))
    bot.process_update(dict(update))
    assert len(replies) == 1


def test_seen_updates_is_bounded():
    seen = bot.SeenUpdates(capacity=3)
    for i in range(10):
        seen.first_seen(i)
    assert len(seen._set) == 3
    # The most recent ids are still remembered.
    assert seen.first_seen(9) is False


def test_webhook_url_generation(bot_env):
    assert config.webhook_url() == "https://bot.ngrok-free.dev/telegram/webhook"


def test_register_webhook_uses_configured_url_and_secret(bot_env, monkeypatch):
    calls = {}

    def fake_set_webhook(url, secret_token=None, drop_pending_updates=False):
        calls["url"] = url
        calls["secret"] = secret_token
        calls["drop"] = drop_pending_updates
        return True

    monkeypatch.setattr(telegram_api, "set_webhook", fake_set_webhook)
    monkeypatch.setattr(telegram_api, "set_my_commands", lambda cmds: True)

    url = bot.register_webhook()

    assert url == "https://bot.ngrok-free.dev/telegram/webhook"
    assert calls["url"] == url
    assert calls["secret"] == "swordfish"
    assert calls["drop"] is False


def test_register_webhook_skips_without_base_url(clean_env, monkeypatch):
    called = {"n": 0}
    monkeypatch.setattr(
        telegram_api, "set_webhook", lambda *a, **k: called.__setitem__("n", called["n"] + 1)
    )
    assert bot.register_webhook() is None
    assert called["n"] == 0


def test_register_webhook_with_retry_stops_on_success(bot_env, monkeypatch):
    attempts = {"n": 0}

    def flaky():
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise telegram_api.TelegramTransportError("proxy down")
        return "https://bot.ngrok-free.dev/telegram/webhook"

    monkeypatch.setattr(bot, "register_webhook", flaky)
    monkeypatch.setattr(bot, "WEBHOOK_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(bot, "WEBHOOK_RETRY_MAX_SECONDS", 0.02)

    stop = threading.Event()
    bot.register_webhook_with_retry(stop)
    assert attempts["n"] == 3


def test_register_webhook_with_retry_honours_shutdown(bot_env, monkeypatch):
    monkeypatch.setattr(
        bot, "register_webhook",
        lambda: (_ for _ in ()).throw(telegram_api.TelegramTransportError("down")),
    )
    monkeypatch.setattr(bot, "WEBHOOK_RETRY_SECONDS", 5)
    stop = threading.Event()
    stop.set()
    bot.register_webhook_with_retry(stop)  # returns immediately


def test_check_command_runs_in_background(bot_env, replies, monkeypatch):
    """The webhook must return before the slow check completes."""
    started = threading.Event()
    release = threading.Event()

    def slow_check(chat_id):
        started.set()
        release.wait(timeout=5)
        replies.append((chat_id, "done"))

    monkeypatch.setattr(bot, "_check_job", slow_check)

    bot.handle_command(777, "/check")
    assert started.wait(timeout=2)
    # The "started" acknowledgement was sent immediately.
    assert replies[0][1].startswith("⏳")
    release.set()
    assert _wait(lambda: any(r[1] == "done" for r in replies))


def test_overlapping_checks_are_rejected(bot_env, replies, monkeypatch):
    monkeypatch.setattr(bot, "_run_check_all", lambda: "result")
    # Simulate a check already running.
    bot.SERVICE._check_lock.acquire()
    try:
        bot._check_job(777)
    finally:
        bot.SERVICE._check_lock.release()
    assert "در حال اجراست" in replies[0][1]


def test_shutdown_returns_503(bot_env, server):
    bot._SHUTDOWN.set()
    try:
        assert _post(server.server_address[1], {"update_id": 99}, secret="swordfish") == 503
    finally:
        bot._SHUTDOWN.clear()


def test_worker_pool_bounded():
    pool = bot.WorkerPool(size=1)
    release = threading.Event()

    assert pool.submit(release.wait, 5) is True
    # Pool is saturated: second submit is refused rather than unbounded.
    assert pool.submit(lambda: None) is False
    release.set()
    time.sleep(0.1)


def test_main_refuses_to_start_without_webhook_secret(clean_env, monkeypatch, caplog):
    clean_env.setenv("TELEGRAM_BOT_TOKEN", "123:TOKEN")
    clean_env.setenv("TELEGRAM_OWNER_ID", "777")
    clean_env.setenv("NGROK_DOMAIN", "bot.ngrok-free.dev")
    clean_env.setenv("WEBHOOK_BASE_URL", "https://bot.ngrok-free.dev")

    monkeypatch.setattr(bot.logging, "basicConfig", lambda **kwargs: None)
    monkeypatch.setattr(bot.checker, "_prepare_data_dir", lambda: None)
    monkeypatch.setattr(bot.checker, "acquire_instance_lock", lambda *a, **k: None)
    monkeypatch.setattr(
        bot.telegram_api,
        "get_me",
        lambda: (_ for _ in ()).throw(
            AssertionError("Telegram must not be called")
        ),
    )

    assert bot.main() == 1

    messages = " ".join(record.getMessage() for record in caplog.records)
    assert "TELEGRAM_WEBHOOK_SECRET" in messages


"""Tests for telegram_api.py. All HTTP is mocked; nothing hits the network."""

import json
import logging

import pytest
import requests

import telegram_api


class FakeResponse:
    def __init__(self, status=200, payload=None, headers=None):
        self.status_code = status
        self._payload = payload
        self.headers = headers or {}
        self.text = json.dumps(payload) if payload is not None else ""

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeSession:
    """Records calls and returns queued responses or raises queued errors."""

    def __init__(self, results):
        self.results = list(results)
        self.calls = []
        self.trust_env = True
        self.headers = {}
        self.closed = False

    def _next(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def get(self, url, **kwargs):
        return self._next("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self._next("POST", url, **kwargs)

    def close(self):
        self.closed = True


@pytest.fixture
def bot_env(clean_env):
    clean_env.setenv("TELEGRAM_BOT_TOKEN", "123:SECRET-TOKEN")
    clean_env.setenv("TELEGRAM_API_BASE", "https://api.telegram.org")
    return clean_env


def _install(monkeypatch, session):
    monkeypatch.setattr(telegram_api, "_build_session", lambda: session)


def test_proxy_is_passed_to_every_request(bot_env, monkeypatch):
    bot_env.setenv("TELEGRAM_PROXY_URL", "socks5h://127.0.0.1:10808")
    session = FakeSession([FakeResponse(payload={"ok": True, "result": True})])
    _install(monkeypatch, session)

    telegram_api.send_message(42, "hi")

    call = session.calls[0]
    assert call["proxies"] == {
        "http": "socks5h://127.0.0.1:10808",
        "https": "socks5h://127.0.0.1:10808",
    }
    # socks5h keeps DNS on the proxy side.
    assert call["proxies"]["https"].startswith("socks5h://")


def test_trust_env_disabled(bot_env):
    session = telegram_api._build_session()
    try:
        assert session.trust_env is False
    finally:
        session.close()


def test_no_proxy_configured_sends_direct(bot_env, monkeypatch):
    session = FakeSession([FakeResponse(payload={"ok": True, "result": True})])
    _install(monkeypatch, session)

    telegram_api.send_message(42, "hi")

    assert session.calls[0]["proxies"] is None


def test_proxy_failure_never_falls_back_to_direct(bot_env, monkeypatch):
    bot_env.setenv("TELEGRAM_PROXY_URL", "socks5h://127.0.0.1:10808")
    session = FakeSession(
        [requests.exceptions.ProxyError("proxy down")] * 5
    )
    _install(monkeypatch, session)

    with pytest.raises(telegram_api.TelegramTransportError):
        telegram_api.send_message(42, "hi")

    # Exactly one attempt: sendMessage is not retried on ambiguous failures.
    assert len(session.calls) == 1
    assert all(c["proxies"] for c in session.calls)


def test_send_message_not_retried_on_timeout(bot_env, monkeypatch):
    session = FakeSession([requests.exceptions.Timeout("slow")] * 5)
    _install(monkeypatch, session)

    with pytest.raises(telegram_api.TelegramTransportError):
        telegram_api.send_message(42, "hi")

    assert len(session.calls) == 1


def test_idempotent_method_retried_on_transport_error(bot_env, monkeypatch):
    bot_env.setenv("TELEGRAM_MAX_ATTEMPTS", "3")
    session = FakeSession([
        requests.exceptions.ConnectionError("reset"),
        requests.exceptions.ConnectionError("reset"),
        FakeResponse(payload={"ok": True, "result": {"id": 1}}),
    ])
    _install(monkeypatch, session)

    result = telegram_api.get_me()

    assert result == {"id": 1}
    assert len(session.calls) == 3


def test_rate_limit_honours_retry_after(bot_env, monkeypatch):
    bot_env.setenv("TELEGRAM_MAX_ATTEMPTS", "2")
    session = FakeSession([
        FakeResponse(
            status=429,
            payload={"ok": False, "parameters": {"retry_after": 7}},
        ),
        FakeResponse(payload={"ok": True, "result": {"message_id": 9}}),
    ])
    _install(monkeypatch, session)

    slept = []
    result = telegram_api.call(
        "sendMessage", {"chat_id": 1, "text": "x"}, sleep=slept.append
    )

    assert result == {"message_id": 9}
    assert slept == [7.0]
    assert len(session.calls) == 2


def test_rate_limit_uses_header_when_body_missing(bot_env, monkeypatch):
    bot_env.setenv("TELEGRAM_MAX_ATTEMPTS", "2")
    session = FakeSession([
        FakeResponse(
            status=429, payload={"ok": False},
            headers={"Retry-After": "3"},
        ),
        FakeResponse(payload={"ok": True, "result": True}),
    ])
    _install(monkeypatch, session)

    slept = []
    telegram_api.call(
        "sendMessage", {"chat_id": 1, "text": "x"}, sleep=slept.append
    )
    assert slept == [3.0]


def test_rate_limit_gives_up_after_max_attempts(bot_env, monkeypatch):
    bot_env.setenv("TELEGRAM_MAX_ATTEMPTS", "2")
    session = FakeSession([
        FakeResponse(
            status=429,
            payload={"ok": False, "parameters": {"retry_after": 1}},
        ),
        FakeResponse(
            status=429,
            payload={"ok": False, "parameters": {"retry_after": 1}},
        ),
    ])
    _install(monkeypatch, session)

    with pytest.raises(telegram_api.TelegramRateLimitError):
        telegram_api.call(
            "sendMessage", {"chat_id": 1, "text": "x"},
            sleep=lambda s: None,
        )
    assert len(session.calls) == 2


def test_api_error_is_not_retried(bot_env, monkeypatch):
    session = FakeSession([
        FakeResponse(
            status=400,
            payload={"ok": False, "description": "chat not found"},
        ),
    ])
    _install(monkeypatch, session)

    with pytest.raises(telegram_api.TelegramAPIError) as exc:
        telegram_api.send_message(999, "hi")

    assert "chat not found" in str(exc.value)
    assert len(session.calls) == 1


def test_ok_false_is_an_api_error(bot_env, monkeypatch):
    session = FakeSession([
        FakeResponse(status=200, payload={"ok": False, "description": "forbidden"}),
    ])
    _install(monkeypatch, session)

    with pytest.raises(telegram_api.TelegramAPIError):
        telegram_api.get_me()


def test_invalid_json_is_an_api_error(bot_env, monkeypatch):
    session = FakeSession([FakeResponse(status=200, payload=None)])
    _install(monkeypatch, session)

    with pytest.raises(telegram_api.TelegramAPIError):
        telegram_api.get_me()


def test_token_never_appears_in_errors(bot_env, monkeypatch):
    session = FakeSession([requests.exceptions.Timeout("slow")])
    _install(monkeypatch, session)

    with pytest.raises(telegram_api.TelegramTransportError) as exc:
        telegram_api.send_message(1, "x")

    assert "SECRET-TOKEN" not in str(exc.value)
    assert "123:" not in str(exc.value)


def test_safe_url_redacts_token(bot_env):
    safe = telegram_api._safe_url("sendMessage")
    assert "SECRET-TOKEN" not in safe
    assert safe == "api.telegram.org/sendMessage"


def test_set_webhook_does_not_drop_pending_by_default(bot_env, monkeypatch):
    session = FakeSession([FakeResponse(payload={"ok": True, "result": True})])
    _install(monkeypatch, session)

    telegram_api.set_webhook("https://example.test/telegram/webhook", "sec")

    body = session.calls[0]["json"]
    assert body["drop_pending_updates"] is False
    assert body["secret_token"] == "sec"
    assert body["url"] == "https://example.test/telegram/webhook"
    assert body["allowed_updates"] == ["message"]


def test_answer_callback_query_payload(bot_env, monkeypatch):
    session = FakeSession([FakeResponse(payload={"ok": True, "result": True})])
    _install(monkeypatch, session)

    telegram_api.answer_callback_query("cb1", text="ok")

    body = session.calls[0]["json"]
    assert body["callback_query_id"] == "cb1"
    assert body["text"] == "ok"


def test_session_is_closed(bot_env, monkeypatch):
    session = FakeSession([FakeResponse(payload={"ok": True, "result": True})])
    _install(monkeypatch, session)

    telegram_api.get_me()
    assert session.closed is True


def test_transport_error_hides_token_bearing_cause(bot_env, monkeypatch):
    """``from None`` keeps the token-bearing URL out of the exception chain."""
    token = "123:SECRET-TOKEN"
    leaked_url = f"https://api.telegram.org/bot{token}/getMe"
    bot_env.setenv("TELEGRAM_MAX_ATTEMPTS", "1")
    session = FakeSession([requests.exceptions.ConnectionError(leaked_url)] * 3)
    _install(monkeypatch, session)

    with pytest.raises(telegram_api.TelegramTransportError) as excinfo:
        telegram_api.call("getMe", sleep=lambda seconds: None)

    error = excinfo.value
    assert error.__cause__ is None
    assert error.__suppress_context__ is True
    assert "SECRET-TOKEN" not in str(error)


def test_logger_exception_does_not_leak_token(bot_env, monkeypatch, caplog):
    """A ConnectionError carrying the token must not reach the log output."""
    token = "123:SECRET-TOKEN"
    leaked_url = f"https://api.telegram.org/bot{token}/getMe"
    bot_env.setenv("TELEGRAM_MAX_ATTEMPTS", "1")
    session = FakeSession([requests.exceptions.ConnectionError(leaked_url)] * 3)
    _install(monkeypatch, session)
    telegram_api.install_token_redaction_filter()

    with caplog.at_level(logging.ERROR, logger="foodPlanChecker.telegram"):
        try:
            telegram_api.call("getMe", sleep=lambda seconds: None)
        except telegram_api.TelegramTransportError as exc:
            telegram_api.logger.exception("Telegram call failed: %s", exc)

    assert "SECRET-TOKEN" not in caplog.text

    # Format every record (tracebacks included) the way a handler would.
    formatter = logging.Formatter("%(levelname)s %(name)s %(message)s")
    rendered = "\n".join(formatter.format(record) for record in caplog.records)
    assert "SECRET-TOKEN" not in rendered
    assert "TelegramTransportError" in rendered


def test_token_redaction_filter_scrubs_foreign_logs(bot_env, caplog):
    """Records from other loggers are scrubbed by the root-handler filter."""
    token = "123:SECRET-TOKEN"
    leaked_url = f"https://api.telegram.org/bot{token}/getMe"
    telegram_api.install_token_redaction_filter()

    other = logging.getLogger("foodPlanChecker.other")
    with caplog.at_level(logging.ERROR):
        other.error("request to %s failed", leaked_url)
        try:
            raise RuntimeError(f"boom at {leaked_url}")
        except RuntimeError:
            other.exception("unexpected failure")

    assert "SECRET-TOKEN" not in caplog.text
    assert "bot<redacted>" in caplog.text


def test_non_dict_json_payload_is_an_api_error(bot_env, monkeypatch):
    session = FakeSession([FakeResponse(status=200, payload=["not", "a", "dict"])])
    _install(monkeypatch, session)

    with pytest.raises(telegram_api.TelegramAPIError) as excinfo:
        telegram_api.get_me()

    assert "invalid JSON response" in str(excinfo.value)


def test_non_dict_json_payload_on_rate_limit_uses_header(bot_env, monkeypatch):
    bot_env.setenv("TELEGRAM_MAX_ATTEMPTS", "2")
    session = FakeSession([
        FakeResponse(
            status=429,
            payload=["rate", "limited"],
            headers={"Retry-After": "2"},
        ),
        FakeResponse(payload={"ok": True, "result": {"id": 5}}),
    ])
    _install(monkeypatch, session)

    slept = []
    result = telegram_api.call("getMe", sleep=slept.append)

    assert result == {"id": 5}
    assert slept == [2.0]



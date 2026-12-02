"""Tests for config.py: env parsing, proxy validation, webhook URL rules."""

import pytest

import config


def test_proxy_unset_means_direct(clean_env):
    assert config.proxy_url() is None
    ok, message = config.describe_proxy()
    assert ok and "direct" in message


def test_proxy_socks5h_accepted(clean_env):
    clean_env.setenv("TELEGRAM_PROXY_URL", "socks5h://127.0.0.1:10808")
    assert config.proxy_url() == "socks5h://127.0.0.1:10808"
    ok, message = config.describe_proxy()
    assert ok and "socks5h" in message


def test_proxy_blank_is_treated_as_unset(clean_env):
    clean_env.setenv("TELEGRAM_PROXY_URL", "   ")
    assert config.proxy_url() is None


@pytest.mark.parametrize("bad", ["ftp://host:1", "127.0.0.1:10808", "socks5h://"])
def test_proxy_invalid_scheme_rejected(clean_env, bad):
    clean_env.setenv("TELEGRAM_PROXY_URL", bad)
    with pytest.raises(config.ConfigError):
        config.proxy_url()


def test_describe_proxy_reports_invalid(clean_env):
    clean_env.setenv("TELEGRAM_PROXY_URL", "ftp://nope")
    ok, message = config.describe_proxy()
    assert ok is False and "TELEGRAM_PROXY_URL" in message


def test_webhook_url_joins_base_and_path(clean_env):
    clean_env.setenv("NGROK_DOMAIN", "bot.ngrok-free.dev")
    clean_env.setenv("WEBHOOK_BASE_URL", "https://bot.ngrok-free.dev/")
    assert config.webhook_url() == "https://bot.ngrok-free.dev/telegram/webhook"


def test_webhook_base_requires_http_scheme(clean_env):
    clean_env.setenv("WEBHOOK_BASE_URL", "bot.ngrok-free.dev")
    with pytest.raises(config.ConfigError):
        config.webhook_base_url()


def test_webhook_domain_mismatch_raises(clean_env):
    clean_env.setenv("NGROK_DOMAIN", "a.ngrok-free.dev")
    clean_env.setenv("WEBHOOK_BASE_URL", "https://b.ngrok-free.dev")
    with pytest.raises(config.ConfigError) as exc:
        config.validate_webhook_config()
    assert "must equal NGROK_DOMAIN" in str(exc.value)


def test_webhook_base_without_domain_raises(clean_env):
    clean_env.setenv("WEBHOOK_BASE_URL", "https://bot.ngrok-free.dev")
    with pytest.raises(config.ConfigError):
        config.validate_webhook_config()


def test_webhook_domain_without_base_warns(clean_env):
    clean_env.setenv("NGROK_DOMAIN", "bot.ngrok-free.dev")
    warnings = config.validate_webhook_config()
    assert any("WEBHOOK_BASE_URL" in w for w in warnings)


def test_missing_secret_with_public_base_is_fatal(clean_env):
    clean_env.setenv("NGROK_DOMAIN", "bot.ngrok-free.dev")
    clean_env.setenv("WEBHOOK_BASE_URL", "https://bot.ngrok-free.dev")
    with pytest.raises(config.ConfigError) as excinfo:
        config.validate_webhook_config()
    message = str(excinfo.value)
    assert "TELEGRAM_WEBHOOK_SECRET" in message
    assert "ALLOW_INSECURE_WEBHOOK" in message


def test_missing_secret_without_public_base_only_warns(clean_env):
    warnings = config.validate_webhook_config()
    assert any("TELEGRAM_WEBHOOK_SECRET" in w for w in warnings)


def test_insecure_webhook_opt_out_downgrades_to_warning(clean_env):
    clean_env.setenv("NGROK_DOMAIN", "bot.ngrok-free.dev")
    clean_env.setenv("WEBHOOK_BASE_URL", "https://bot.ngrok-free.dev")
    clean_env.setenv("ALLOW_INSECURE_WEBHOOK", "1")
    warnings = config.validate_webhook_config()
    assert any("TELEGRAM_WEBHOOK_SECRET" in w for w in warnings)


def test_valid_config_has_no_warnings(clean_env):
    clean_env.setenv("NGROK_DOMAIN", "bot.ngrok-free.dev")
    clean_env.setenv("WEBHOOK_BASE_URL", "https://bot.ngrok-free.dev")
    clean_env.setenv("TELEGRAM_WEBHOOK_SECRET", "s3cret")
    assert config.validate_webhook_config() == []


def test_timeouts_and_attempts(clean_env):
    assert config.request_timeout() == (5.0, 20.0)
    assert config.max_attempts() == 3
    clean_env.setenv("TELEGRAM_CONNECT_TIMEOUT", "2")
    clean_env.setenv("TELEGRAM_READ_TIMEOUT", "7")
    clean_env.setenv("TELEGRAM_MAX_ATTEMPTS", "5")
    assert config.request_timeout() == (2.0, 7.0)
    assert config.max_attempts() == 5


def test_invalid_numeric_env_raises(clean_env):
    clean_env.setenv("WEBHOOK_PORT", "not-a-port")
    with pytest.raises(config.ConfigError):
        config.webhook_port()


def test_webhook_binds_loopback_by_default(clean_env):
    assert config.webhook_host() == "127.0.0.1"
    assert config.webhook_port() == 8080

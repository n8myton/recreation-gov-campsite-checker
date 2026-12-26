import json
from unittest.mock import Mock

import pytest

from src.telegram_bot import telegram_handler


SECRET = "test-secret_123"
WRONG_SECRET = "wrong-secret_456"
HEADER = "X-Telegram-Bot-Api-Secret-Token"
USER_ID = 123456
FORBIDDEN = {"statusCode": 403, "body": json.dumps({"error": "Forbidden"})}


@pytest.fixture
def command(monkeypatch):
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", str(USER_ID))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("CONFIG_BUCKET", "test-bucket")
    start_command = Mock()
    monkeypatch.setattr(telegram_handler, "handle_start_command", start_command)
    return start_command


@pytest.fixture
def notification(monkeypatch):
    notify = Mock()
    monkeypatch.setattr(telegram_handler, "send_telegram_notification", notify)
    return notify


@pytest.fixture
def message():
    return {"body": json.dumps({
        "message": {"from": {"id": USER_ID}, "chat": {"id": USER_ID}, "text": "/start"}
    })}


@pytest.mark.parametrize("header", [HEADER, HEADER.lower()])
def test_matching_secret_dispatches_command(monkeypatch, command, message, header):
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", f" {SECRET} ")
    message["headers"] = {header: SECRET}

    assert telegram_handler.lambda_handler(message, None) == {"statusCode": 200, "body": "OK"}
    command.assert_called_once()
    assert command.call_args.args[:2] == (USER_ID, "test-token")


@pytest.mark.parametrize("headers", [{}, None, {HEADER: WRONG_SECRET}, {HEADER: "秘密"}])
def test_missing_or_wrong_secret_is_rejected(command, notification, message, headers, capsys):
    if headers is not None:
        message["headers"] = headers

    assert telegram_handler.lambda_handler(message, None) == FORBIDDEN
    command.assert_not_called()
    notification.assert_not_called()
    log = capsys.readouterr().out
    assert "Rejecting Telegram webhook" in log
    assert SECRET not in log
    assert WRONG_SECRET not in log


@pytest.mark.parametrize("configured_secret", [None, "", "   "])
def test_no_configured_secret_fails_closed(
    monkeypatch, command, notification, message, configured_secret, capsys
):
    if configured_secret is None:
        monkeypatch.delenv("TELEGRAM_WEBHOOK_SECRET")
    else:
        monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", configured_secret)
    message["headers"] = {HEADER: SECRET}

    assert telegram_handler.lambda_handler(message, None) == FORBIDDEN
    command.assert_not_called()
    notification.assert_not_called()
    assert "WARNING: TELEGRAM_WEBHOOK_SECRET" in capsys.readouterr().out


def test_rejection_happens_before_parsing_body(command):
    assert telegram_handler.lambda_handler({"body": "not-json"}, None) == FORBIDDEN
    command.assert_not_called()

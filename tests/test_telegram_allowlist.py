import json
from unittest.mock import Mock

import pytest

from src.telegram_bot import telegram_handler


OWNER_ID = 4294967297
OTHER_ALLOWED_ID = 4294967298
STRANGER_ID = 4294967299
OK = {"statusCode": 200, "body": "OK"}
TEST_WEBHOOK_SECRET = "test-webhook-secret"


def webhook_event(**update):
    return {
        "headers": {"X-Telegram-Bot-Api-Secret-Token": TEST_WEBHOOK_SECRET},
        "body": json.dumps(update),
    }


@pytest.fixture
def send_notification(monkeypatch):
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", TEST_WEBHOOK_SECRET)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("CONFIG_BUCKET", "test-bucket")
    notify = Mock()
    monkeypatch.setattr(telegram_handler, "send_telegram_notification", notify)
    return notify


@pytest.mark.parametrize("user_id", [OWNER_ID, OTHER_ALLOWED_ID])
def test_allowed_user_gets_welcome(monkeypatch, send_notification, user_id):
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", f" {OWNER_ID}, , invalid, {OTHER_ALLOWED_ID} ")
    event = webhook_event(message={"from": {"id": user_id}, "chat": {"id": -123}, "text": "/start"})

    assert telegram_handler.lambda_handler(event, None) == OK
    send_notification.assert_called_once()
    chat_id, text, token = send_notification.call_args.args
    assert chat_id == -123
    assert "Welcome to Campsite Bot!" in text
    assert token == "test-token"


@pytest.mark.parametrize("sender", [{}, {"from": {}}, {"from": {"id": STRANGER_ID}}])
def test_chat_id_does_not_authorize_a_message(monkeypatch, send_notification, sender, capsys):
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", str(OWNER_ID))
    manual_check = Mock()
    monkeypatch.setattr(telegram_handler, "handle_manual_check_request", manual_check)
    event = webhook_event(message={**sender, "chat": {"id": OWNER_ID}, "text": "/check"})

    assert telegram_handler.lambda_handler(event, None) == OK
    manual_check.assert_not_called()
    send_notification.assert_not_called()
    assert f"unauthorized Telegram user {sender.get('from', {}).get('id')}" in capsys.readouterr().out


@pytest.mark.parametrize("allowlist", [None, "", " , invalid, -123"])
def test_allowlist_with_no_valid_ids_replies_to_no_one(monkeypatch, send_notification, allowlist, capsys):
    if allowlist is None:
        monkeypatch.delenv("ALLOWED_TELEGRAM_USER_IDS", raising=False)
    else:
        monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", allowlist)
    event = webhook_event(message={"from": {"id": OWNER_ID}, "chat": {"id": OWNER_ID}, "text": "/start"})

    assert telegram_handler.lambda_handler(event, None) == OK
    send_notification.assert_not_called()
    assert "ALLOWED_TELEGRAM_USER_IDS has no valid IDs" in capsys.readouterr().out


def test_unsupported_callback_remains_ignored(monkeypatch, send_notification):
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", str(OWNER_ID))
    event = webhook_event(callback_query={"from": {"id": OWNER_ID}, "data": "check"})

    assert telegram_handler.lambda_handler(event, None) == OK
    send_notification.assert_not_called()
